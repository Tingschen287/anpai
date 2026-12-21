-- MS additive ledger DDL for readers and contract tests. Apply after the base schema.
-- The service installs these objects when the ledger adapters initialize.
-- This script adds no version entry and performs no data recovery or backfill.
BEGIN;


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

-- Dispatch

CREATE TABLE IF NOT EXISTS dispatch_rules (revision INTEGER PRIMARY KEY, settings TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS dispatch_briefs (
    bot_id TEXT,
    version INTEGER,
    sha256 TEXT NOT NULL,
    PRIMARY KEY(bot_id,version),
    FOREIGN KEY(bot_id,version) REFERENCES bot_versions(bot_id,version)
);

CREATE TABLE IF NOT EXISTS dispatch_blocks (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    request_id TEXT NOT NULL UNIQUE,
    report TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS dispatch_blocks_task ON dispatch_blocks(task_id);

CREATE TABLE IF NOT EXISTS dispatch_roles (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    role TEXT NOT NULL,
    rules_revision INTEGER NOT NULL,
    applied_rules TEXT NOT NULL
);

-- Binding

CREATE TABLE IF NOT EXISTS thread_event_sources (
    event_id TEXT PRIMARY KEY REFERENCES events(id),
    plugin_id TEXT NOT NULL REFERENCES plugins(id)
);

CREATE TABLE IF NOT EXISTS thread_bindings (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    group_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    source_plugin_id TEXT NOT NULL REFERENCES plugins(id),
    worker_bot_id TEXT NOT NULL REFERENCES bots(id),
    grant_id TEXT NOT NULL UNIQUE,
    granted_by TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    task_revision INTEGER NOT NULL,
    initial_event_id TEXT NOT NULL UNIQUE REFERENCES thread_event_sources(event_id),
    initial_session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
    state TEXT NOT NULL CHECK(state IN ('active','unbound')),
    bound_at TEXT NOT NULL,
    unbound_at TEXT,
    unbind_reason TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_thread_binding
ON thread_bindings(source,group_id,thread_id) WHERE state='active';

CREATE TABLE IF NOT EXISTS thread_deliveries (
    enqueue_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    binding_id TEXT NOT NULL REFERENCES thread_bindings(id),
    event_id TEXT NOT NULL UNIQUE REFERENCES thread_event_sources(event_id),
    state TEXT NOT NULL CHECK(state IN ('queued','starting','delivered','blocked','rerouted')),
    target_session_id TEXT UNIQUE REFERENCES sessions(id),
    message_id TEXT UNIQUE REFERENCES messages(mid),
    turn_id TEXT UNIQUE REFERENCES session_turns(id),
    final_route TEXT,
    reason TEXT
);

CREATE INDEX IF NOT EXISTS thread_delivery_page
ON thread_deliveries(binding_id,enqueue_seq);

-- Run stop

CREATE TABLE IF NOT EXISTS run_input_leases (
    run_id TEXT PRIMARY KEY REFERENCES runs(id),
    turn_id TEXT NOT NULL UNIQUE REFERENCES session_turns(id),
    resource_id TEXT NOT NULL REFERENCES input_resources(id),
    owner_principal TEXT NOT NULL,
    generation INTEGER NOT NULL,
    UNIQUE(resource_id, generation)
);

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
);

-- Run resolution

CREATE TABLE IF NOT EXISTS run_resolution_evidence (
    run_id TEXT NOT NULL REFERENCES runs(id),
    kind TEXT NOT NULL CHECK(kind IN ('processes','artifacts')),
    evidence TEXT NOT NULL CHECK(json_valid(evidence)), PRIMARY KEY(run_id,kind));

CREATE TABLE IF NOT EXISTS run_resolutions (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
    decided_by TEXT NOT NULL REFERENCES owner_principals(principal_id),
    decided_at TEXT NOT NULL, view_id TEXT NOT NULL,
    choice TEXT NOT NULL CHECK(choice IN ('done','failed','keep_unknown')),
    note TEXT NOT NULL, stop_status TEXT NOT NULL CHECK(stop_status IN ('missing','insufficient','verified')),
    applied_status TEXT NOT NULL CHECK(applied_status IN ('unknown','failed','done')),
    evidence TEXT NOT NULL CHECK(json_valid(evidence)), UNIQUE(run_id,view_id));

CREATE INDEX IF NOT EXISTS run_resolutions_run ON run_resolutions(run_id);

-- Owner acceptance

CREATE TABLE IF NOT EXISTS owner_reviews (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    revision INTEGER NOT NULL CHECK(revision>0),
    verdict TEXT NOT NULL CHECK(verdict IN ('accept','rework')),
    reason TEXT NOT NULL,
    decided_by TEXT NOT NULL REFERENCES owner_principals(principal_id),
    decided_at TEXT NOT NULL,
    run_watermark INTEGER NOT NULL CHECK(run_watermark>=0),
    UNIQUE(task_id, revision, run_watermark));

CREATE INDEX IF NOT EXISTS owner_reviews_task ON owner_reviews(task_id);

CREATE TRIGGER IF NOT EXISTS immutable_owner_review BEFORE UPDATE ON owner_reviews
    BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;

CREATE TRIGGER IF NOT EXISTS no_delete_owner_review BEFORE DELETE ON owner_reviews
    BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;

COMMIT;
