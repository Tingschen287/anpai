"""Session image ledger over the existing v4 ledger; `Store` attaches it as `store.images`.

Additive only (`images.sql`): the ledger keeps `user_version` 4, so a build
without images still opens it. Files live under `<data_dir>/images/` and are
named by content digest only; this module records references, bindings and the
delivery state of a turn's images. It never stores image bytes.
"""
import re
import sqlite3
from pathlib import Path

from .sqlite import StoreError, _now

_ID = re.compile(r"[0-9a-f]{32}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _digest(value):
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise StoreError("INVALID_REQUEST", "invalid digest")
    return value


class ImageLedger:
    def __init__(self, store):
        self.store = store
        statements, pending = [], ""
        for line in Path(__file__).with_name("images.sql").read_text(encoding="utf-8").splitlines(keepends=True):
            pending += line
            if sqlite3.complete_statement(pending):
                statements.append(pending)
                pending = ""
        with store._write():
            for statement in statements:
                store._conn.execute(statement)

    def _write(self):
        return self.store._write()

    def _rows(self, sql, *args):
        with self.store._lock:
            return [dict(row) for row in self.store._conn.execute(sql, args)]

    # -- uploads ---------------------------------------------------------
    def unbound_bytes(self, session_id, principal):
        return sum(row["total"] for row in self._rows(
            "SELECT coalesce(sum(bytes),0) AS total FROM images WHERE state='ready' AND session_id=? AND principal=?"
            " UNION ALL SELECT coalesce(sum(total_bytes),0) FROM image_uploads WHERE state='open' AND session_id=? AND principal=?",
            session_id, principal, session_id, principal))

    def principal_unbound_bytes(self, principal):
        return sum(row["total"] for row in self._rows(
            "SELECT coalesce(sum(bytes),0) AS total FROM images WHERE state='ready' AND principal=?"
            " UNION ALL SELECT coalesce(sum(total_bytes),0) FROM image_uploads WHERE state='open' AND principal=?",
            principal, principal))

    def start_upload(self, upload_id, session_id, principal, media_type, total_bytes, chunks, *, now, expires_at):
        with self._write():
            self.store._conn.execute(
                "INSERT INTO image_uploads VALUES(?,?,?,?,?,?,'open',?,?)",
                (upload_id, session_id, principal, media_type, total_bytes, chunks, now, expires_at))

    def upload(self, upload_id):
        found = self._rows("SELECT * FROM image_uploads WHERE id=?", upload_id)
        if not found:
            raise StoreError("NOT_FOUND")
        return found[0]

    def put_chunk(self, upload_id, seq, digest, size):
        """A replayed chunk must carry the same bytes; another byte sequence for the same
        position is a conflict. Returns the stored chunk count."""
        with self._write():
            old = self.store._conn.execute(
                "SELECT sha256 FROM image_chunks WHERE upload_id=? AND seq=?", (upload_id, seq)).fetchone()
            if old:
                if old["sha256"] != digest:
                    raise StoreError("CONFLICT", "这个分块已经收到过不同的内容")
            else:
                self.store._conn.execute("INSERT INTO image_chunks VALUES(?,?,?,?)", (upload_id, seq, digest, size))
            return self.store._conn.execute(
                "SELECT count(*) FROM image_chunks WHERE upload_id=?", (upload_id,)).fetchone()[0]

    def chunks(self, upload_id):
        return {row["seq"]: row for row in self._rows(
            "SELECT seq,sha256,bytes FROM image_chunks WHERE upload_id=? ORDER BY seq", upload_id)}

    def finish_upload(self, upload_id, *, now):
        with self._write():
            self.store._conn.execute("UPDATE image_uploads SET state='completed' WHERE id=? AND state='open'", (upload_id,))

    # -- images ----------------------------------------------------------
    def create_image(self, row):
        with self._write():
            self.store._conn.execute(
                "INSERT INTO images(id,session_id,principal,state,media_type,width,height,bytes,upload_bytes,sha256,"
                "upload_sha256,upload_id,created_at,expires_at) VALUES(?,?,?,'ready',?,?,?,?,?,?,?,?,?,?)",
                (row["id"], row["session_id"], row["principal"], row["media_type"], row["width"], row["height"],
                 row["bytes"], row["upload_bytes"], row["sha256"], row["upload_sha256"], row["upload_id"],
                 row["created_at"], row["expires_at"]))

    def image_of_upload(self, upload_id):
        found = self._rows("SELECT * FROM images WHERE upload_id=?", upload_id)
        if not found:
            raise StoreError("NOT_FOUND")
        return found[0]

    def get_image(self, image_id):
        found = self._rows("SELECT * FROM images WHERE id=?", image_id)
        if not found:
            raise StoreError("NOT_FOUND")
        return found[0]

    def bind(self, mid, session_id, principal, ids, *, now):
        """Bind ordered, ready, unexpired images of this session and principal to one message."""
        with self._write():
            bound = []
            for position, image_id in enumerate(ids):
                found = self.store._conn.execute(
                    "SELECT session_id,principal,state,expires_at FROM images WHERE id=?", (image_id,)).fetchone()
                if not found or found["state"] != "ready":
                    raise StoreError("INVALID_REQUEST", "图片引用无效或已过期，请重新添加")
                if found["session_id"] != session_id or found["principal"] != principal:
                    raise StoreError("FORBIDDEN", "图片不属于这个会话")
                if found["expires_at"] <= now:
                    raise StoreError("INVALID_REQUEST", "图片上传已过期，请重新添加")
                updated = self.store._conn.execute(
                    "UPDATE images SET state='bound',bound_mid=?,position=? WHERE id=? AND state='ready'",
                    (mid, position, image_id))
                if updated.rowcount != 1:
                    raise StoreError("CONFLICT", "图片已经被另一条消息使用")
                bound.append(position)
            return bound

    def images_for_message(self, mid):
        return self._rows(
            "SELECT id,sha256,position,media_type,width,height,bytes,upload_bytes FROM images"
            " WHERE bound_mid=? AND state='bound' ORDER BY position", mid)

    def referenced(self, digests):
        """Which of these normalized digests are still referenced by a live row."""
        if not digests:
            return set()
        marks = ",".join("?" * len(digests))
        return {row["sha256"] for row in self._rows(
            f"SELECT DISTINCT sha256 FROM images WHERE state IN ('ready','bound') AND sha256 IN ({marks})", *digests)}

    def expire(self, *, now):
        """Expire old uploads and unbound images. Returns (stage ids, digests) whose files
        may now be removed once no live row references them, then drops the discarded rows."""
        with self._write():
            stale = [row["id"] for row in self._rows(
                "SELECT id FROM image_uploads WHERE state='open' AND expires_at<=?", now)]
            self.store._conn.execute("UPDATE image_uploads SET state='expired' WHERE state='open' AND expires_at<=?", (now,))
            expired = self._rows("SELECT id,sha256 FROM images WHERE state='ready' AND expires_at<=?", now)
            ids = [row["id"] for row in expired]
            if ids:
                self.store._conn.execute(
                    f"UPDATE images SET state='discarded' WHERE id IN ({','.join('?' * len(ids))})", ids)
                self.store._conn.execute(
                    f"DELETE FROM images WHERE id IN ({','.join('?' * len(ids))})", ids)
            self.store._conn.execute("DELETE FROM image_chunks WHERE upload_id IN (SELECT id FROM image_uploads WHERE state IN ('expired','completed') AND expires_at<=?)", (now,))
            self.store._conn.execute("DELETE FROM image_uploads WHERE state='expired' AND expires_at<=?", (now,))
            self.store._conn.execute("DELETE FROM image_uploads WHERE state='completed' AND expires_at<=?", (now,))
        return stale, {row["sha256"] for row in expired}

    # -- delivery --------------------------------------------------------
    def set_delivery(self, turn_id, state, reason="", *, now):
        with self._write():
            found = self.store._conn.execute("SELECT 1 FROM turn_image_delivery WHERE turn_id=?", (turn_id,)).fetchone()
            if found:
                self.store._conn.execute(
                    "UPDATE turn_image_delivery SET state=?,reason=?,updated_at=? WHERE turn_id=?",
                    (state, reason, now, turn_id))
            else:
                if state != "pending":
                    raise StoreError("CONFLICT", "图片交付记录必须从待交付开始")
                self.store._conn.execute("INSERT INTO turn_image_delivery VALUES(?,?,?,?)", (turn_id, state, reason, now))
            return self.delivery(turn_id)

    def delivery(self, turn_id):
        found = self._rows("SELECT state,reason FROM turn_image_delivery WHERE turn_id=?", turn_id)
        if not found:
            return None
        return {key: value for key, value in found[0].items() if value} | {"state": found[0]["state"]}
