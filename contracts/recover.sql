-- Run in one service startup transaction before accepting new work.
BEGIN IMMEDIATE;
UPDATE sessions SET state='unknown' WHERE state IN ('starting','idle','busy');
UPDATE runs SET status='unknown' WHERE status='running';
UPDATE session_turns SET state='unknown' WHERE state IN ('running','cancel_pending');
UPDATE action_invocations SET status='unknown' WHERE status IN ('queued','running');
UPDATE input_resources SET generation=generation+1 WHERE id IN (SELECT resource_id FROM input_leases);
DELETE FROM input_leases;
-- No inserts, no message delivery, no dispatch: human/lead must choose a new run.
COMMIT;
