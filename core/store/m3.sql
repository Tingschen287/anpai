ALTER TABLE events ADD COLUMN processing TEXT CHECK(processing IS NULL OR json_valid(processing));
CREATE TABLE event_links(
  event_id TEXT NOT NULL REFERENCES events(id), fingerprint TEXT NOT NULL,
  bot_id TEXT REFERENCES bots(id), session_id TEXT REFERENCES sessions(id),
  message_id TEXT REFERENCES messages(mid), action_id TEXT REFERENCES action_invocations(id),
  decision_id TEXT REFERENCES decisions(id),
  PRIMARY KEY(event_id,fingerprint),
  CHECK(bot_id IS NOT NULL OR session_id IS NOT NULL OR message_id IS NOT NULL OR action_id IS NOT NULL OR decision_id IS NOT NULL)
);
CREATE TABLE event_operations(
  event_id TEXT NOT NULL REFERENCES events(id), kind TEXT NOT NULL,
  operation_key TEXT NOT NULL, request_hash TEXT NOT NULL, response TEXT NOT NULL CHECK(json_valid(response)),
  PRIMARY KEY(event_id,kind,operation_key)
);
CREATE TABLE plugin_runtime(
  plugin_id TEXT PRIMARY KEY REFERENCES plugins(id),
  state TEXT NOT NULL CHECK(state IN ('running','disconnected','crashed','timed_out','quarantined')),
  reason TEXT
);
CREATE TABLE plugin_access(
  plugin_id TEXT PRIMARY KEY REFERENCES plugins(id),
  declared_permissions TEXT CHECK(declared_permissions IS NULL OR json_valid(declared_permissions)),
  revision INTEGER NOT NULL CHECK(revision>0)
);
INSERT INTO plugin_access SELECT id,NULL,1 FROM plugins;
