-- M5 storage additions. Additive only: applied on every open after the v3
-- migration, so user_version and schema_migrations stay at 3 and a build
-- without M5 can still open the ledger.

-- One row per (consumer, event). The claim is committed before the consumer's
-- effects run; a crash leaves it processing, which recovery turns into unknown.
CREATE TABLE IF NOT EXISTS m5_event_consumptions(
  consumer TEXT NOT NULL,
  event_id TEXT NOT NULL REFERENCES events(id),
  request_hash TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('processing','done','unknown')),
  response TEXT CHECK(response IS NULL OR json_valid(response)),
  PRIMARY KEY(consumer,event_id)
);

-- Where a workspace_checks row came from. One check per workspace and event.
CREATE TABLE IF NOT EXISTS m5_workspace_check_details(
  check_id TEXT PRIMARY KEY REFERENCES workspace_checks(id),
  path TEXT NOT NULL,
  event_key TEXT,
  decision_id TEXT REFERENCES decisions(id),
  request_hash TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS m5_workspace_check_event
  ON m5_workspace_check_details(path,event_key) WHERE event_key IS NOT NULL;

-- The reviewed diff of a bundled knowledge candidate and the Decision that
-- approves it. One proposal per candidate, one candidate per Decision.
CREATE TABLE IF NOT EXISTS m5_candidate_proposals(
  candidate_id TEXT PRIMARY KEY REFERENCES knowledge_candidates(id),
  decision_id TEXT NOT NULL UNIQUE REFERENCES decisions(id),
  path TEXT NOT NULL,
  diff TEXT NOT NULL,
  diff_sha256 TEXT NOT NULL CHECK(length(diff_sha256)=64)
);

CREATE INDEX IF NOT EXISTS m5_candidates_state ON knowledge_candidates(state);
CREATE INDEX IF NOT EXISTS m5_tasks_line ON tasks(line_id) WHERE line_id IS NOT NULL;

-- The default project of each workspace the owner set up, assigned once at
-- initialize, mount, or the first start of a build that knows default projects.
CREATE TABLE IF NOT EXISTS m5_workspace_projects(
  path TEXT PRIMARY KEY,
  project TEXT NOT NULL CHECK(length(project) BETWEEN 1 AND 64 AND project NOT GLOB '*[^a-z0-9-]*'),
  assigned_at TEXT NOT NULL
);

-- The project of a workspace-level Decision. A Decision proposed for an action
-- keeps its project in action.arguments.project and has no row here.
CREATE TABLE IF NOT EXISTS m5_decision_projects(
  decision_id TEXT PRIMARY KEY REFERENCES decisions(id),
  project TEXT NOT NULL CHECK(length(project) BETWEEN 1 AND 64 AND project NOT GLOB '*[^a-z0-9-]*')
);
CREATE INDEX IF NOT EXISTS m5_decision_projects_project ON m5_decision_projects(project);
