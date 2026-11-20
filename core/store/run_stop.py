"""Durable lineage for service-created Run leases and signed stop attempts."""
from .sqlite import StoreError


class RunStopLedger:
    def __init__(self, store):
        self.store, self.db = store, store._conn
        with store._write():
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS run_input_leases (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    turn_id TEXT NOT NULL UNIQUE REFERENCES session_turns(id),
                    resource_id TEXT NOT NULL REFERENCES input_resources(id),
                    owner_principal TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    UNIQUE(resource_id, generation)
                )""")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS run_stop_attempts (
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    turn_id TEXT NOT NULL REFERENCES session_turns(id),
                    attempt_id TEXT NOT NULL,
                    actor_principal TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    control_generation INTEGER,
                    outcome TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY(run_id, attempt_id)
                )""")


    def _read(self, sql, *args):
        with self.store._lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def record_input(self, run_id, turn_id, lease):
        with self.store._write():
            self.db.execute('INSERT INTO run_input_leases VALUES(?,?,?,?,?)',
                            (run_id, turn_id, lease['resource_id'], lease['principal'], lease['generation']))

    def provenance(self, run_id):
        return self._read('SELECT * FROM run_input_leases WHERE run_id=?', run_id)

    def attempt(self, run_id, attempt_id):
        return self._read('SELECT * FROM run_stop_attempts WHERE run_id=? AND attempt_id=?', run_id, attempt_id)

    def _latest_claim(self, run_id):
        return self._read('SELECT * FROM run_stop_attempts WHERE run_id=? AND control_generation IS NOT NULL '
                          'ORDER BY control_generation DESC LIMIT 1', run_id)

    def _current(self, source, claim):
        generation = claim['control_generation'] if claim else source['generation']
        return self._read("""
            SELECT l.* FROM input_leases l JOIN input_resources r ON r.id=l.resource_id
            WHERE l.resource_id=? AND l.generation=? AND r.generation=l.generation
              AND l.holder='terminal' AND l.principal=?
            """, source['resource_id'], generation, source['owner_principal'])

    def denial(self, run_id, turn_id, attempt_id, principal, at, reason):
        with self.store._write():
            self.db.execute('INSERT INTO run_stop_attempts VALUES(?,?,?,?,?,?,?,?)',
                            (run_id, turn_id, attempt_id, principal, at, None, 'rejected', reason))

    def claim(self, source, attempt_id, principal, at, expires_at):
        """Revoke the proven service fence and persist the one stop-only replacement."""
        with self.store._write():
            run_id = source['run_id']
            previous = self._latest_claim(run_id)
            if previous and previous['outcome'] != 'refused':
                raise StoreError('CONFLICT', 'STOP_ALREADY_CLAIMED')
            current = self._current(source, previous)
            if current is None:
                raise StoreError('TURN_STOP_UNCONFIRMED', 'LEASE_LINEAGE_MISMATCH')
            self.store.release_lease(current['resource_id'], current['lease_id'], current['generation'])
            lease = self.store.acquire_lease(current['resource_id'], current['principal'], 'terminal', expires_at)
            self.db.execute('INSERT INTO run_stop_attempts VALUES(?,?,?,?,?,?,?,?)',
                            (run_id, source['turn_id'], attempt_id, principal, at,
                             lease['generation'], 'claimed', 'FENCE_REVOKED'))
            return lease

    def refused(self, run_id, attempt_id, reason):
        with self.store._write():
            self.db.execute("UPDATE run_stop_attempts SET outcome='refused',reason=? "
                            "WHERE run_id=? AND attempt_id=? AND outcome='claimed'", (reason, run_id, attempt_id))

    def settled(self, run_id, state):
        with self.store._write():
            if state == 'unknown':
                self.db.execute("UPDATE run_stop_attempts SET outcome='unconfirmed',reason='TURN_STOP_UNCONFIRMED' "
                                "WHERE run_id=? AND outcome='claimed'", (run_id,))
            elif state == 'interrupted':
                self.db.execute("UPDATE run_stop_attempts SET outcome='stopped',reason='TURN_STOP_EVIDENCE' "
                                "WHERE run_id=? AND outcome='claimed'", (run_id,))

    def release(self, run_id):
        with self.store._write():
            source = self.provenance(run_id)
            if source is None:
                return False
            current = self._current(source, self._latest_claim(run_id))
            if current is not None:
                self.store.release_lease(current['resource_id'], current['lease_id'], current['generation'])
            return True
