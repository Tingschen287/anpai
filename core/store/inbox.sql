-- Additive ledger tables. A conversation starts at a Session and only signed resume extends it.
CREATE TABLE IF NOT EXISTS inbox_conversations (
    session_id TEXT PRIMARY KEY REFERENCES sessions(id),
    conversation_id TEXT NOT NULL REFERENCES sessions(id),
    previous_session_id TEXT NOT NULL REFERENCES sessions(id)
);
CREATE INDEX IF NOT EXISTS inbox_conversation_sessions ON inbox_conversations(conversation_id);

CREATE TABLE IF NOT EXISTS inbox_origins (
    source_kind TEXT NOT NULL CHECK(source_kind IN ('decision_answer','run_outcome')),
    source_id TEXT NOT NULL,
    recipient_bot_id TEXT NOT NULL REFERENCES bots(id),
    conversation_id TEXT NOT NULL REFERENCES sessions(id),
    origin_session_id TEXT NOT NULL REFERENCES sessions(id),
    origin_turn_id TEXT REFERENCES session_turns(id),
    asking_run_id TEXT REFERENCES runs(id),
    PRIMARY KEY(source_kind, source_id)
);
CREATE INDEX IF NOT EXISTS inbox_run_questions ON inbox_origins(asking_run_id) WHERE asking_run_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS inbox_queues (
    recipient_bot_id TEXT PRIMARY KEY REFERENCES bots(id),
    next_enqueue_seq INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS inbox_items (
    id TEXT PRIMARY KEY,
    recipient_bot_id TEXT NOT NULL REFERENCES inbox_queues(recipient_bot_id),
    conversation_id TEXT NOT NULL REFERENCES sessions(id),
    origin_session_id TEXT NOT NULL REFERENCES sessions(id),
    origin_turn_id TEXT REFERENCES session_turns(id),
    source_kind TEXT NOT NULL CHECK(source_kind IN ('decision_answer','handoff','run_outcome')),
    source_id TEXT NOT NULL,
    envelope_mid TEXT REFERENCES messages(mid),
    enqueue_seq INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','starting','delivered','blocked')),
    blocked_reason TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(recipient_bot_id, source_kind, source_id),
    UNIQUE(recipient_bot_id, enqueue_seq)
);
CREATE INDEX IF NOT EXISTS inbox_pending ON inbox_items(recipient_bot_id, enqueue_seq) WHERE state!='delivered';
CREATE TABLE IF NOT EXISTS inbox_starts (
    item_id TEXT PRIMARY KEY REFERENCES inbox_items(id),
    target_session_id TEXT NOT NULL REFERENCES sessions(id),
    message_id TEXT NOT NULL UNIQUE,
    turn_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN ('reserved','started','not_started','unconfirmed'))
);
CREATE TABLE IF NOT EXISTS inbox_receipts (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL UNIQUE REFERENCES inbox_starts(item_id),
    target_session_id TEXT NOT NULL REFERENCES sessions(id),
    message_id TEXT NOT NULL UNIQUE REFERENCES messages(mid),
    turn_id TEXT NOT NULL UNIQUE REFERENCES session_turns(id),
    started_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_recoveries (
    id TEXT PRIMARY KEY,
    recipient_bot_id TEXT NOT NULL REFERENCES inbox_queues(recipient_bot_id),
    service_generation TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','confirmed')),
    confirmed_at TEXT,
    confirmed_by TEXT REFERENCES owner_principals(principal_id),
    UNIQUE(recipient_bot_id, service_generation)
);
CREATE INDEX IF NOT EXISTS inbox_recovery_bot ON inbox_recoveries(recipient_bot_id);
CREATE TABLE IF NOT EXISTS inbox_forwards (
    mid TEXT PRIMARY KEY REFERENCES messages(mid),
    source_mid TEXT NOT NULL REFERENCES messages(mid),
    sender_session_id TEXT NOT NULL REFERENCES sessions(id)
);
CREATE TABLE IF NOT EXISTS run_outcomes (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    turn_id TEXT REFERENCES session_turns(id),
    cause_ref TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('result','needs_decision','silent')),
    handoff_mid TEXT REFERENCES messages(mid),
    decision_id TEXT REFERENCES decisions(id),
    recorded_at TEXT NOT NULL,
    UNIQUE(run_id,cause_ref)
);

-- Existing manual, dispatch and external starts must respect an occupied inbox queue.
CREATE TRIGGER IF NOT EXISTS inbox_turn_guard BEFORE INSERT ON session_turns WHEN EXISTS (
    SELECT 1 FROM inbox_items i JOIN inbox_starts a ON a.item_id=i.id
    JOIN sessions s ON s.id=NEW.session_id AND s.bot_id=i.recipient_bot_id
    LEFT JOIN session_turns t ON t.id=a.turn_id
    WHERE a.turn_id!=NEW.id AND (
        (a.state='reserved' AND i.state='starting') OR
        t.state IN ('running','cancel_pending') OR
        (t.state='unknown' AND NOT EXISTS (
            SELECT 1 FROM turn_unknown_resolutions r JOIN turn_stop_evidence e ON e.turn_id=r.turn_id
            WHERE r.turn_id=t.id))
    )
) BEGIN
    SELECT RAISE(ABORT,'TURN_STOP_UNCONFIRMED');
END;
