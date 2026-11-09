-- Run in one service startup transaction before accepting new work.
BEGIN IMMEDIATE;
UPDATE sessions SET state='unknown' WHERE state IN ('starting','idle','busy');
UPDATE runs SET status='unknown' WHERE status='running';
-- No inserts, no message delivery, no dispatch: human/lead must choose a new run.
COMMIT;
