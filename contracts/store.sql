-- Draft 1; service is the only writer. All connections MUST enable foreign_keys.
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
BEGIN;
CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, checksum TEXT NOT NULL, applied_at TEXT NOT NULL);
CREATE TABLE bots(id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0), definition TEXT NOT NULL CHECK(json_valid(definition)));
CREATE TABLE bot_versions(bot_id TEXT REFERENCES bots(id), version INTEGER CHECK(version>0), content_hash TEXT NOT NULL CHECK(length(content_hash)=64), created_at TEXT NOT NULL, PRIMARY KEY(bot_id,version));
CREATE TABLE sessions(id TEXT PRIMARY KEY, bot_id TEXT NOT NULL, bot_version INTEGER NOT NULL, cli TEXT NOT NULL, cli_session_id TEXT, state TEXT NOT NULL CHECK(state IN ('starting','idle','busy','ended','unknown')), origin TEXT NOT NULL CHECK(origin IN ('human','event','dispatch')), workdir TEXT NOT NULL, started_at TEXT NOT NULL, UNIQUE(id,bot_id,bot_version), FOREIGN KEY(bot_id,bot_version) REFERENCES bot_versions(bot_id,version));
CREATE TABLE lines(id TEXT PRIMARY KEY, name TEXT NOT NULL, lead_bot TEXT NOT NULL REFERENCES bots(id), handbook_dir TEXT NOT NULL, schedule TEXT NOT NULL, inputs TEXT NOT NULL CHECK(json_valid(inputs)), trust TEXT NOT NULL CHECK(trust IN ('owner','external')));
CREATE TABLE tasks(id TEXT PRIMARY KEY, title TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'new' CHECK(state IN ('new','running','waiting','done','dropped')), owner_bot TEXT NOT NULL REFERENCES bots(id), change INTEGER NOT NULL CHECK(change IN (0,1)), revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0), line_id TEXT REFERENCES lines(id), graph_ref TEXT CHECK(graph_ref IS NULL OR json_valid(graph_ref)), evidence TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence)), external_ref TEXT, created_by TEXT NOT NULL);
CREATE TABLE runs(id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), executor TEXT NOT NULL REFERENCES bots(id), model TEXT NOT NULL, effort TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('queued','running','done','failed','unknown')), tokens_in INTEGER CHECK(tokens_in IS NULL OR tokens_in>=0), tokens_out INTEGER CHECK(tokens_out IS NULL OR tokens_out>=0), out_dir TEXT NOT NULL, verdict TEXT NOT NULL CHECK(verdict IN ('pending','pass','rework','fail')), session_id TEXT NOT NULL, bot_version INTEGER NOT NULL CHECK(bot_version>0), task_revision INTEGER NOT NULL CHECK(task_revision>0), FOREIGN KEY(session_id,executor,bot_version) REFERENCES sessions(id,bot_id,bot_version));
-- run_watermark is the largest immutable runs.rowid for this task at review time.
CREATE TABLE reviews(id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL CHECK(revision>0), reviewer_bot TEXT NOT NULL REFERENCES bots(id), verdict TEXT NOT NULL CHECK(verdict IN ('pass','rework','fail')), notes_ref TEXT NOT NULL CHECK(json_valid(notes_ref)), run_watermark INTEGER NOT NULL DEFAULT 0 CHECK(run_watermark>=0));
CREATE TRIGGER independent_review BEFORE INSERT ON reviews WHEN NEW.reviewer_bot=(SELECT owner_bot FROM tasks WHERE id=NEW.task_id) OR EXISTS(SELECT 1 FROM runs WHERE task_id=NEW.task_id AND executor=NEW.reviewer_bot) BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER current_review BEFORE INSERT ON reviews WHEN NEW.revision!=(SELECT revision FROM tasks WHERE id=NEW.task_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER review_run_watermark BEFORE INSERT ON reviews WHEN NEW.run_watermark!=COALESCE((SELECT max(rowid) FROM runs WHERE task_id=NEW.task_id),0) OR EXISTS(SELECT 1 FROM runs WHERE task_id=NEW.task_id AND status IN ('queued','running','unknown')) BEGIN SELECT RAISE(ABORT,'REVIEW_REQUIRED'); END;
CREATE TRIGGER immutable_review BEFORE UPDATE ON reviews BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER no_delete_review BEFORE DELETE ON reviews BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER new_task BEFORE INSERT ON tasks WHEN NEW.state!='new' BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER graph_state BEFORE UPDATE OF state ON tasks WHEN OLD.graph_ref IS NOT NULL AND NEW.state!=OLD.state AND NOT EXISTS(SELECT 1 FROM projection_context WHERE task_id=OLD.id AND state=NEW.state) BEGIN SELECT RAISE(ABORT,'GRAPH_OWNED'); END;
CREATE TRIGGER graph_ref_immutable BEFORE UPDATE OF graph_ref ON tasks WHEN OLD.graph_ref IS NOT NULL AND NEW.graph_ref IS NOT OLD.graph_ref BEGIN SELECT RAISE(ABORT,'GRAPH_OWNED'); END;
CREATE TRIGGER task_transition BEFORE UPDATE OF state ON tasks WHEN NEW.state!=OLD.state AND NOT EXISTS(SELECT 1 FROM projection_context WHERE task_id=OLD.id AND state=NEW.state) AND NOT ((OLD.state='new' AND NEW.state IN ('running','dropped')) OR (OLD.state='running' AND NEW.state IN ('waiting','done','dropped')) OR (OLD.state='waiting' AND NEW.state IN ('running','done','dropped'))) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER terminal_task BEFORE UPDATE ON tasks WHEN OLD.state IN ('done','dropped') AND NOT (NEW.state!=OLD.state AND EXISTS(SELECT 1 FROM projection_context WHERE task_id=OLD.id AND state=NEW.state) AND NEW.id=OLD.id AND NEW.title=OLD.title AND NEW.owner_bot=OLD.owner_bot AND NEW.change=OLD.change AND NEW.revision=OLD.revision+1 AND NEW.line_id IS OLD.line_id AND NEW.graph_ref IS OLD.graph_ref AND NEW.evidence=OLD.evidence AND NEW.external_ref IS OLD.external_ref AND NEW.created_by=OLD.created_by) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER unsettled_run_before_done BEFORE UPDATE ON tasks WHEN NEW.state='done' AND EXISTS(SELECT 1 FROM runs WHERE task_id=NEW.id AND status IN ('queued','running','unknown')) BEGIN SELECT RAISE(ABORT,'REVIEW_REQUIRED'); END;
CREATE TRIGGER pass_before_done BEFORE UPDATE ON tasks WHEN NEW.state='done' AND NEW.change=1 AND NOT EXISTS(SELECT 1 FROM reviews r WHERE r.task_id=NEW.id AND r.revision=NEW.revision AND r.verdict='pass' AND r.rowid=(SELECT max(rowid) FROM reviews WHERE task_id=NEW.id AND revision=NEW.revision) AND r.run_watermark=COALESCE((SELECT max(rowid) FROM runs WHERE task_id=NEW.id),0) AND r.reviewer_bot!=NEW.owner_bot AND NOT EXISTS(SELECT 1 FROM runs WHERE task_id=NEW.id AND executor=r.reviewer_bot)) BEGIN SELECT RAISE(ABORT,'REVIEW_REQUIRED'); END;
CREATE TRIGGER no_run_after_terminal BEFORE INSERT ON runs WHEN (SELECT state FROM tasks WHERE id=NEW.task_id) IN ('done','dropped') BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER initial_run_status BEFORE INSERT ON runs WHEN NEW.status NOT IN ('queued','running') BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER current_run BEFORE INSERT ON runs WHEN NEW.task_revision!=(SELECT revision FROM tasks WHERE id=NEW.task_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER immutable_run_identity BEFORE UPDATE ON runs WHEN NEW.id!=OLD.id OR NEW.task_id!=OLD.task_id OR NEW.executor!=OLD.executor OR NEW.session_id!=OLD.session_id OR NEW.bot_version!=OLD.bot_version OR NEW.task_revision!=OLD.task_revision OR NEW.rowid!=OLD.rowid BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER no_delete_run BEFORE DELETE ON runs BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER run_transition BEFORE UPDATE OF status ON runs WHEN NEW.status!=OLD.status AND NOT ((OLD.status='queued' AND NEW.status IN ('running','failed','unknown')) OR (OLD.status='running' AND NEW.status IN ('done','failed','unknown')) OR (OLD.status='unknown' AND NEW.status IN ('done','failed'))) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER immutable_finished_run BEFORE UPDATE ON runs WHEN OLD.status IN ('done','failed') BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER revision_guard BEFORE UPDATE ON tasks WHEN (NEW.owner_bot!=OLD.owner_bot OR NEW.change!=OLD.change OR NEW.title!=OLD.title OR NEW.evidence!=OLD.evidence) AND NEW.revision!=OLD.revision+1 BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER session_transition BEFORE UPDATE OF state ON sessions WHEN NEW.state!=OLD.state AND NOT (NEW.state='unknown' OR (OLD.state='starting' AND NEW.state IN ('idle','ended')) OR (OLD.state='idle' AND NEW.state IN ('busy','ended')) OR (OLD.state='busy' AND NEW.state IN ('idle','ended'))) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TABLE events(id TEXT PRIMARY KEY, source TEXT NOT NULL, sender_id TEXT NOT NULL, raw_ref TEXT NOT NULL CHECK(json_valid(raw_ref)), dedupe_key TEXT NOT NULL, trust TEXT NOT NULL CHECK(trust IN ('owner','colleague','external')), triage TEXT CHECK(triage IS NULL OR json_valid(triage)), route TEXT CHECK(route IN ('ignore','list','wake','escalate')), received_at TEXT NOT NULL, UNIQUE(source,dedupe_key));
CREATE TABLE messages(mid TEXT PRIMARY KEY, thread TEXT NOT NULL, "from" TEXT NOT NULL, "to" TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('dispatch','handoff','notice','question','receipt')), trust TEXT NOT NULL CHECK(trust IN ('owner','colleague','external')), hop INTEGER NOT NULL CHECK(hop BETWEEN 0 AND 8), body_ref TEXT NOT NULL CHECK(json_valid(body_ref)));
CREATE TABLE content_objects(sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64), path TEXT NOT NULL UNIQUE, created_by TEXT NOT NULL);
CREATE TABLE content_grants(sha256 TEXT NOT NULL REFERENCES content_objects(sha256), principal TEXT NOT NULL, PRIMARY KEY(sha256,principal));
CREATE TABLE session_messages(seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id), mid TEXT NOT NULL UNIQUE REFERENCES messages(mid), created_at TEXT NOT NULL);
-- Principals can only be populated by verified service adapters, never request bodies.
CREATE TABLE principals(id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('human','bot','plugin')), via TEXT NOT NULL CHECK(via IN ('mac_signed','web_passkey','session','stdio')), CHECK((kind='human' AND via IN ('mac_signed','web_passkey')) OR (kind!='human' AND via IN ('session','stdio'))));
-- The trusted identity adapter alone registers a verified human as owner.
CREATE TABLE owner_principals(principal_id TEXT PRIMARY KEY REFERENCES principals(id));
CREATE TRIGGER owner_is_human BEFORE INSERT ON owner_principals WHEN NOT EXISTS(SELECT 1 FROM principals WHERE id=NEW.principal_id AND kind='human') BEGIN SELECT RAISE(ABORT,'HUMAN_PROOF_REQUIRED'); END;
CREATE TABLE decisions(id TEXT PRIMARY KEY, context TEXT NOT NULL, options TEXT NOT NULL CHECK(json_valid(options)), recommend TEXT NOT NULL, action TEXT CHECK(action IS NULL OR json_valid(action)), action_approve_option TEXT, state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','answered','executed','expired')), answer TEXT, answered_by TEXT REFERENCES principals(id), answered_via TEXT, CHECK((action IS NULL AND action_approve_option IS NULL) OR (action IS NOT NULL AND action_approve_option IS NOT NULL)), CHECK((state IN ('open','expired') AND answer IS NULL AND answered_by IS NULL AND answered_via IS NULL) OR (state IN ('answered','executed','expired') AND answer IS NOT NULL AND answered_by IS NOT NULL AND answered_via IS NOT NULL AND answered_via IN ('mac_signed','web_passkey'))));
CREATE TRIGGER human_answer BEFORE UPDATE ON decisions WHEN NEW.state IN ('answered','executed') AND NOT EXISTS(SELECT 1 FROM principals WHERE id=NEW.answered_by AND kind='human' AND via=NEW.answered_via) BEGIN SELECT RAISE(ABORT,'HUMAN_PROOF_REQUIRED'); END;
CREATE TRIGGER decision_insert BEFORE INSERT ON decisions WHEN NEW.state!='open' BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER decision_action_option BEFORE INSERT ON decisions WHEN NEW.action IS NOT NULL AND NOT EXISTS(SELECT 1 FROM json_each(NEW.options) WHERE value=NEW.action_approve_option) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER decision_action_immutable BEFORE UPDATE ON decisions WHEN NEW.action IS NOT OLD.action OR NEW.action_approve_option IS NOT OLD.action_approve_option BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER decision_transition BEFORE UPDATE ON decisions WHEN NOT ((OLD.state='open' AND NEW.state IN ('answered','expired')) OR (OLD.state='answered' AND NEW.state IN ('executed','expired'))) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER expired_without_new_answer BEFORE UPDATE ON decisions WHEN OLD.state='open' AND NEW.state='expired' AND (NEW.answer IS NOT NULL OR NEW.answered_by IS NOT NULL OR NEW.answered_via IS NOT NULL) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER decision_audit_immutable BEFORE UPDATE ON decisions WHEN OLD.state='answered' AND (NEW.answer IS NOT OLD.answer OR NEW.answered_by IS NOT OLD.answered_by OR NEW.answered_via IS NOT OLD.answered_via) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER no_delete_decision BEFORE DELETE ON decisions BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TABLE limits(scope TEXT NOT NULL CHECK(scope IN ('bot','source','thread','global')), key TEXT NOT NULL, metric TEXT NOT NULL CHECK(metric IN ('tokens','runs','wakeups','turns','hops')), period TEXT NOT NULL CHECK(period IN ('day','thread')), timezone TEXT NOT NULL, window_start TEXT NOT NULL, maximum INTEGER NOT NULL CHECK(maximum>=0), used INTEGER NOT NULL CHECK(used>=0), tripped INTEGER NOT NULL CHECK(tripped IN (0,1)), PRIMARY KEY(scope,key,metric,period,timezone,window_start), CHECK((scope='bot' AND metric IN ('tokens','runs') AND period='day') OR (scope='source' AND metric='wakeups' AND period='day') OR (scope='global' AND key='*' AND metric IN ('tokens','runs','wakeups') AND period='day') OR (scope='thread' AND metric IN ('turns','hops') AND period='thread')));
CREATE TABLE knowledge_candidates(id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id), line_id TEXT REFERENCES lines(id), target TEXT NOT NULL CHECK(target IN ('lesson','runbook','memory','rule')), content_ref TEXT NOT NULL CHECK(json_valid(content_ref)), dedupe_key TEXT NOT NULL UNIQUE, origin_trust TEXT NOT NULL CHECK(origin_trust IN ('owner','colleague','external')), state TEXT NOT NULL CHECK(state IN ('proposed','bundled','accepted','rejected')));
CREATE TABLE distributions(id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('skill','mcp','rule','guard')), source TEXT NOT NULL CHECK(json_valid(source)), targets TEXT NOT NULL CHECK(json_valid(targets)), enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), last_hash TEXT);
CREATE TABLE workspace_checks(id TEXT PRIMARY KEY, passed INTEGER NOT NULL CHECK(passed IN (0,1)), issues TEXT NOT NULL CHECK(json_valid(issues)));
CREATE TABLE plugins(id TEXT PRIMARY KEY, manifest_hash TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)));
CREATE TABLE grants(plugin_id TEXT REFERENCES plugins(id), permission TEXT, PRIMARY KEY(plugin_id,permission));
CREATE TABLE lifecycle_subscriptions(plugin_id TEXT NOT NULL REFERENCES plugins(id), kind TEXT NOT NULL CHECK(kind IN ('task.created','task.updated','run.created','run.started','run.finished')), PRIMARY KEY(plugin_id,kind));
CREATE TABLE lifecycle_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL CHECK(kind IN ('task.created','task.updated','run.created','run.started','run.finished')), cause_id TEXT, data TEXT NOT NULL CHECK(json_valid(data)));
CREATE TABLE lifecycle_deliveries(plugin_id TEXT NOT NULL REFERENCES plugins(id), event_id TEXT NOT NULL REFERENCES lifecycle_events(event_id), status TEXT NOT NULL CHECK(status IN ('pending','acked')), PRIMARY KEY(plugin_id,event_id));
CREATE TRIGGER lifecycle_delivery_subscribed BEFORE INSERT ON lifecycle_deliveries WHEN NEW.status!='pending' OR NOT EXISTS(SELECT 1 FROM lifecycle_events e JOIN lifecycle_subscriptions s ON s.kind=e.kind WHERE e.event_id=NEW.event_id AND s.plugin_id=NEW.plugin_id) BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER lifecycle_ack_only BEFORE UPDATE ON lifecycle_deliveries WHEN OLD.status!='pending' OR NEW.status!='acked' OR NEW.plugin_id!=OLD.plugin_id OR NEW.event_id!=OLD.event_id BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- Only core.store writes these tables; the host derives plugin_id from the authenticated connection.
CREATE TABLE projection_owners(task_id TEXT PRIMARY KEY REFERENCES tasks(id), plugin_id TEXT NOT NULL REFERENCES plugins(id));
CREATE TABLE task_projection_observations(task_id TEXT NOT NULL REFERENCES tasks(id), plugin_id TEXT NOT NULL REFERENCES plugins(id), source_ref TEXT NOT NULL CHECK(json_valid(source_ref)), source_revision INTEGER NOT NULL CHECK(source_revision>0), source_state TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('new','running','waiting','done','dropped')), PRIMARY KEY(task_id,source_revision));
CREATE TRIGGER projection_observe BEFORE INSERT ON task_projection_observations WHEN NOT EXISTS(SELECT 1 FROM projection_owners o JOIN tasks t ON t.id=o.task_id JOIN plugins p ON p.id=o.plugin_id AND p.enabled=1 JOIN grants g ON g.plugin_id=p.id AND g.permission='tasks.project' WHERE o.task_id=NEW.task_id AND o.plugin_id=NEW.plugin_id AND t.graph_ref IS NOT NULL AND json_extract(t.graph_ref,'$.project')=json_extract(NEW.source_ref,'$.project') AND json_extract(t.graph_ref,'$.node')=json_extract(NEW.source_ref,'$.node')) OR NEW.source_revision<=COALESCE((SELECT max(source_revision) FROM task_projection_observations WHERE task_id=NEW.task_id),0) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER projection_observation_immutable BEFORE UPDATE ON task_projection_observations BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER projection_observation_no_delete BEFORE DELETE ON task_projection_observations BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TABLE projection_context(task_id TEXT PRIMARY KEY REFERENCES tasks(id), state TEXT NOT NULL);
CREATE TABLE task_projection_applications(task_id TEXT NOT NULL, source_revision INTEGER NOT NULL, PRIMARY KEY(task_id,source_revision), FOREIGN KEY(task_id,source_revision) REFERENCES task_projection_observations(task_id,source_revision));
CREATE TRIGGER projection_application_immutable BEFORE UPDATE ON task_projection_applications BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER projection_application_no_delete BEFORE DELETE ON task_projection_applications BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER projection_latest BEFORE INSERT ON task_projection_applications WHEN NEW.source_revision!=(SELECT max(source_revision) FROM task_projection_observations WHERE task_id=NEW.task_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER projection_apply AFTER INSERT ON task_projection_applications BEGIN
  INSERT INTO projection_context SELECT task_id,state FROM task_projection_observations WHERE task_id=NEW.task_id AND source_revision=NEW.source_revision;
  UPDATE tasks SET revision=revision+CASE WHEN state IN ('done','dropped') THEN 1 ELSE 0 END, state=(SELECT state FROM projection_context WHERE task_id=NEW.task_id) WHERE id=NEW.task_id AND state!=(SELECT state FROM projection_context WHERE task_id=NEW.task_id);
  DELETE FROM projection_context WHERE task_id=NEW.task_id;
END;
CREATE TABLE action_invocations(id TEXT PRIMARY KEY, principal TEXT NOT NULL, target_kind TEXT NOT NULL CHECK(target_kind IN ('core','plugin')), plugin_id TEXT REFERENCES plugins(id), action TEXT NOT NULL, arguments TEXT NOT NULL CHECK(json_valid(arguments)), effect TEXT NOT NULL CHECK(effect IN ('local','external')), outcome TEXT NOT NULL CHECK(outcome IN ('allow','decision','deny')), status TEXT NOT NULL CHECK(status IN ('queued','running','succeeded','failed','awaiting_decision','denied','shadowed','unknown')), shadow INTEGER NOT NULL CHECK(shadow IN (0,1)), executed INTEGER NOT NULL CHECK(executed IN (0,1)), output_ref TEXT CHECK(output_ref IS NULL OR json_valid(output_ref)), decision_id TEXT REFERENCES decisions(id), created_at TEXT NOT NULL, CHECK((target_kind='core' AND plugin_id IS NULL) OR (target_kind='plugin' AND plugin_id IS NOT NULL)), CHECK(effect!='external' OR (shadow=1 AND executed=0 AND status IN ('awaiting_decision','denied','shadowed','unknown'))), CHECK((status IN ('queued','awaiting_decision','denied','shadowed') AND executed=0) OR (status IN ('running','succeeded','failed') AND executed=1) OR status='unknown'), CHECK((status='awaiting_decision' AND outcome='decision' AND decision_id IS NOT NULL) OR (status='denied' AND outcome='deny') OR (status='shadowed' AND outcome='allow') OR (status IN ('queued','running','succeeded','failed') AND outcome='allow') OR status='unknown'), CHECK(executed=0 OR shadow=0), CHECK(status!='shadowed' OR shadow=1));
CREATE TABLE action_gate_checks(invocation_id TEXT NOT NULL REFERENCES action_invocations(id), seq INTEGER NOT NULL CHECK(seq>0), decision_id TEXT REFERENCES decisions(id), outcome TEXT NOT NULL CHECK(outcome IN ('allow','decision','deny')), shadow INTEGER NOT NULL CHECK(shadow IN (0,1)), decision_proof TEXT CHECK(decision_proof IN ('approval','denial')), PRIMARY KEY(invocation_id,seq), CHECK((decision_id IS NULL AND decision_proof IS NULL) OR (decision_id IS NOT NULL AND decision_proof IS NOT NULL)));
CREATE TRIGGER action_gate_order BEFORE INSERT ON action_gate_checks WHEN NEW.seq!=1+COALESCE((SELECT max(seq) FROM action_gate_checks WHERE invocation_id=NEW.invocation_id),0) OR (NEW.seq=1 AND (NEW.decision_id IS NOT NULL OR NOT EXISTS(SELECT 1 FROM action_invocations a WHERE a.id=NEW.invocation_id AND a.outcome=NEW.outcome AND a.shadow=NEW.shadow))) OR EXISTS(SELECT 1 FROM action_invocations a WHERE a.id=NEW.invocation_id AND a.effect='external' AND NEW.shadow!=1) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER action_gate_decision BEFORE INSERT ON action_gate_checks WHEN NEW.decision_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM decisions d JOIN action_invocations a ON a.id=NEW.invocation_id JOIN principals p ON p.id=d.answered_by AND p.kind='human' AND p.via=d.answered_via WHERE d.id=NEW.decision_id AND a.decision_id=d.id AND d.state='answered' AND d.action_approve_option IS NOT NULL AND EXISTS(SELECT 1 FROM json_each(d.options) WHERE value=d.answer) AND ((NEW.decision_proof='approval' AND d.answer=d.action_approve_option) OR (NEW.decision_proof='denial' AND NEW.outcome='deny' AND d.answer!=d.action_approve_option AND EXISTS(SELECT 1 FROM owner_principals o WHERE o.principal_id=p.id))) AND json_extract(d.action,'$.target.kind')=a.target_kind AND COALESCE(json_extract(d.action,'$.target.plugin_id'),'')=COALESCE(a.plugin_id,'') AND json_extract(d.action,'$.action')=a.action AND json_extract(d.action,'$.arguments')=json(a.arguments)) BEGIN SELECT RAISE(ABORT,'HUMAN_PROOF_REQUIRED'); END;
CREATE TRIGGER action_gate_immutable BEFORE UPDATE ON action_gate_checks BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER action_gate_no_delete BEFORE DELETE ON action_gate_checks BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER action_insert_not_started BEFORE INSERT ON action_invocations WHEN NEW.status IN ('running','succeeded','failed') BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER action_recheck_after_decision BEFORE UPDATE ON action_invocations WHEN OLD.status='awaiting_decision' AND NEW.status!=OLD.status AND NOT EXISTS(SELECT 1 FROM action_gate_checks g WHERE g.invocation_id=OLD.id AND g.seq=(SELECT max(seq) FROM action_gate_checks WHERE invocation_id=OLD.id) AND g.seq>1 AND g.decision_id=OLD.decision_id AND g.outcome=NEW.outcome AND g.shadow=NEW.shadow) BEGIN SELECT RAISE(ABORT,'GATE_REQUIRED'); END;
CREATE TRIGGER action_start_gate BEFORE UPDATE ON action_invocations WHEN OLD.status='queued' AND NEW.status='running' AND NOT EXISTS(SELECT 1 FROM action_gate_checks g WHERE g.invocation_id=OLD.id AND g.seq=(SELECT max(seq) FROM action_gate_checks WHERE invocation_id=OLD.id) AND g.outcome='allow' AND g.shadow=0 AND g.decision_id IS OLD.decision_id AND g.decision_id IS NEW.decision_id AND (g.decision_id IS NULL OR (g.decision_proof='approval' AND EXISTS(SELECT 1 FROM decisions d WHERE d.id=g.decision_id AND d.state='answered' AND d.answer=d.action_approve_option AND d.action_approve_option IS NOT NULL)))) BEGIN SELECT RAISE(ABORT,'GATE_REQUIRED'); END;
CREATE TRIGGER action_transition BEFORE UPDATE OF status ON action_invocations WHEN NEW.status!=OLD.status AND NOT ((OLD.status='queued' AND NEW.status IN ('running','denied','unknown')) OR (OLD.status='running' AND NEW.status IN ('succeeded','failed','unknown')) OR (OLD.status='awaiting_decision' AND NEW.status IN ('queued','denied','shadowed','unknown'))) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER action_identity BEFORE UPDATE ON action_invocations WHEN NEW.id!=OLD.id OR NEW.principal!=OLD.principal OR NEW.target_kind!=OLD.target_kind OR NEW.plugin_id IS NOT OLD.plugin_id OR NEW.action!=OLD.action OR NEW.arguments!=OLD.arguments OR NEW.effect!=OLD.effect OR NEW.created_at!=OLD.created_at OR (OLD.decision_id IS NOT NULL AND NEW.decision_id IS NOT OLD.decision_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER action_finished_immutable BEFORE UPDATE ON action_invocations WHEN OLD.status IN ('succeeded','failed','denied','shadowed') BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER action_no_delete BEFORE DELETE ON action_invocations BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER decision_execution_gate BEFORE UPDATE OF state ON decisions WHEN NEW.state='executed' AND OLD.action IS NOT NULL AND NOT EXISTS(SELECT 1 FROM action_invocations a JOIN action_gate_checks g ON g.invocation_id=a.id AND g.seq=(SELECT max(seq) FROM action_gate_checks WHERE invocation_id=a.id) WHERE a.decision_id=OLD.id AND a.effect='local' AND a.status='succeeded' AND a.executed=1 AND g.seq>1 AND g.decision_id=OLD.id AND g.outcome='allow' AND g.shadow=0) BEGIN SELECT RAISE(ABORT,'GATE_REQUIRED'); END;
-- A native session has one service-controlled lease across all resume incarnations.
CREATE TABLE input_resources(id TEXT PRIMARY KEY, connector_id TEXT NOT NULL, native_session_id TEXT, generation INTEGER NOT NULL DEFAULT 0 CHECK(generation>=0), UNIQUE(connector_id,native_session_id));
CREATE TABLE session_input_resources(session_id TEXT PRIMARY KEY REFERENCES sessions(id), resource_id TEXT NOT NULL REFERENCES input_resources(id));
CREATE TABLE input_leases(resource_id TEXT PRIMARY KEY REFERENCES input_resources(id), lease_id TEXT NOT NULL UNIQUE, generation INTEGER NOT NULL CHECK(generation>0), principal TEXT NOT NULL, holder TEXT NOT NULL CHECK(holder IN ('window','terminal')), expires_at TEXT NOT NULL);
CREATE TABLE input_lease_history(resource_id TEXT NOT NULL REFERENCES input_resources(id), generation INTEGER NOT NULL, PRIMARY KEY(resource_id,generation));
CREATE TRIGGER lease_generation BEFORE INSERT ON input_leases WHEN NEW.generation!=(SELECT generation FROM input_resources WHERE id=NEW.resource_id) OR NEW.generation<=COALESCE((SELECT max(generation) FROM input_lease_history WHERE resource_id=NEW.resource_id),0) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER lease_record AFTER INSERT ON input_leases BEGIN INSERT INTO input_lease_history VALUES(NEW.resource_id,NEW.generation); END;
CREATE TRIGGER lease_identity BEFORE UPDATE ON input_leases WHEN NEW.resource_id!=OLD.resource_id OR NEW.lease_id!=OLD.lease_id OR NEW.generation!=OLD.generation OR NEW.principal!=OLD.principal OR NEW.holder!=OLD.holder BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TABLE session_turns(id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id), state TEXT NOT NULL CHECK(state IN ('running','cancel_pending','interrupted','succeeded','failed','unknown')), started_at TEXT NOT NULL);
CREATE TRIGGER turn_start BEFORE INSERT ON session_turns WHEN NEW.state!='running' BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- The same resource remains blocked across lease holders and resumed sessions.
CREATE TRIGGER turn_resource_guard BEFORE INSERT ON session_turns WHEN NOT EXISTS(SELECT 1 FROM session_input_resources WHERE session_id=NEW.session_id) OR EXISTS(SELECT 1 FROM session_turns WHERE session_id=NEW.session_id AND state='unknown') OR EXISTS(SELECT 1 FROM session_input_resources new_link JOIN session_input_resources old_link ON old_link.resource_id=new_link.resource_id JOIN session_turns t ON t.session_id=old_link.session_id WHERE new_link.session_id=NEW.session_id AND (t.state IN ('running','cancel_pending') OR (t.state='unknown' AND NOT EXISTS(SELECT 1 FROM turn_unknown_resolutions r JOIN turn_stop_evidence e ON e.turn_id=r.turn_id WHERE r.turn_id=t.id)))) BEGIN SELECT RAISE(ABORT,'TURN_STOP_UNCONFIRMED'); END;
CREATE TRIGGER turn_resource_immutable BEFORE UPDATE ON session_input_resources WHEN EXISTS(SELECT 1 FROM session_turns WHERE session_id=OLD.session_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER turn_resource_no_delete BEFORE DELETE ON session_input_resources WHEN EXISTS(SELECT 1 FROM session_turns WHERE session_id=OLD.session_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER turn_identity BEFORE UPDATE ON session_turns WHEN NEW.id!=OLD.id OR NEW.session_id!=OLD.session_id OR NEW.started_at!=OLD.started_at BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER turn_transition BEFORE UPDATE OF state ON session_turns WHEN NEW.state!=OLD.state AND NOT ((OLD.state='running' AND NEW.state IN ('cancel_pending','succeeded','failed','unknown')) OR (OLD.state='cancel_pending' AND NEW.state='unknown') OR (OLD.state='cancel_pending' AND NEW.state='interrupted' AND EXISTS(SELECT 1 FROM turn_stop_evidence WHERE turn_id=OLD.id))) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- Written only by a trusted connector/process supervisor, never by an HTTP client.
CREATE TABLE turn_stop_evidence(turn_id TEXT PRIMARY KEY REFERENCES session_turns(id), kind TEXT NOT NULL CHECK(kind IN ('cancel_receipt','execution_stopped')), evidence_ref TEXT NOT NULL CHECK(json_valid(evidence_ref) AND COALESCE(json_type(evidence_ref,'$.path')='text' AND length(json_extract(evidence_ref,'$.path'))>0 AND json_type(evidence_ref,'$.sha256')='text' AND length(json_extract(evidence_ref,'$.sha256'))=64 AND json_extract(evidence_ref,'$.sha256') NOT GLOB '*[^0-9a-f]*',0)));
CREATE TRIGGER turn_stop_evidence_state BEFORE INSERT ON turn_stop_evidence WHEN NOT EXISTS(SELECT 1 FROM session_turns WHERE id=NEW.turn_id AND state IN ('cancel_pending','unknown')) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER turn_stop_evidence_immutable BEFORE UPDATE ON turn_stop_evidence BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER turn_stop_evidence_no_delete BEFORE DELETE ON turn_stop_evidence BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TABLE turn_unknown_resolutions(turn_id TEXT PRIMARY KEY REFERENCES session_turns(id), resolved_by TEXT NOT NULL REFERENCES owner_principals(principal_id));
CREATE TRIGGER turn_unknown_resolution_owner BEFORE INSERT ON turn_unknown_resolutions WHEN NOT EXISTS(SELECT 1 FROM session_turns t JOIN turn_stop_evidence e ON e.turn_id=t.id JOIN owner_principals o ON o.principal_id=NEW.resolved_by JOIN principals p ON p.id=o.principal_id AND p.kind='human' WHERE t.id=NEW.turn_id AND t.state='unknown') BEGIN SELECT RAISE(ABORT,'HUMAN_PROOF_REQUIRED'); END;
CREATE TRIGGER turn_unknown_resolution_immutable BEFORE UPDATE ON turn_unknown_resolutions BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TRIGGER turn_unknown_resolution_no_delete BEFORE DELETE ON turn_unknown_resolutions BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
CREATE TABLE turn_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT NOT NULL REFERENCES session_turns(id), kind TEXT NOT NULL CHECK(kind IN ('text','tool_call','tool_result','usage','done','error')), late INTEGER NOT NULL CHECK(late IN (0,1)), payload TEXT NOT NULL CHECK(json_valid(payload)));
CREATE TRIGGER turn_event_late BEFORE INSERT ON turn_events WHEN NEW.late!=(SELECT CASE WHEN state!='running' THEN 1 ELSE 0 END FROM session_turns WHERE id=NEW.turn_id) BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TABLE stream_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, epoch TEXT NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL CHECK(json_valid(data)));
CREATE TABLE idempotency(principal TEXT, method TEXT, path TEXT, key TEXT, request_hash TEXT NOT NULL, status_code INTEGER NOT NULL CHECK(status_code BETWEEN 200 AND 599), created_at TEXT NOT NULL, expires_at TEXT NOT NULL, response TEXT NOT NULL CHECK(json_valid(response)), PRIMARY KEY(principal,method,path,key));
-- BEGIN TURN TIMING
ALTER TABLE session_turns ADD COLUMN ended_at TEXT CHECK(ended_at IS NULL OR
    (state IN ('succeeded','failed','interrupted') AND length(ended_at)>0));
ALTER TABLE session_turns ADD COLUMN duration_ms INTEGER CHECK(duration_ms IS NULL OR
    (state IN ('succeeded','failed','interrupted') AND typeof(duration_ms)='integer' AND duration_ms>=0));
ALTER TABLE session_turns ADD COLUMN duration_source TEXT CHECK(
    (duration_source IS NULL AND duration_ms IS NULL) OR
    (duration_source IS NOT NULL AND duration_ms IS NOT NULL AND
        (duration_source='native' OR (duration_source='service' AND ended_at IS NOT NULL))));
CREATE TRIGGER turn_timing_immutable BEFORE UPDATE OF ended_at,duration_ms,duration_source ON session_turns
WHEN OLD.state IN ('succeeded','failed','interrupted') AND
    (NEW.ended_at IS NOT OLD.ended_at OR NEW.duration_ms IS NOT OLD.duration_ms OR NEW.duration_source IS NOT OLD.duration_source)
BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- END TURN TIMING
-- BEGIN SESSION IMAGES
-- Additive: core.store.images applies this block again on every open, so a ledger
-- stays at user_version 4. One row per uploaded image. Files are content-addressed under
-- <data_dir>/images/orig and never named here; `id` is the opaque reference a
-- message carries. `ready` rows are unbound uploads that expire; `bound` rows
-- belong to exactly one message of the same session and principal and are kept
-- with the history.
CREATE TABLE IF NOT EXISTS images(
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  principal TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('ready','bound','discarded')),
  media_type TEXT NOT NULL CHECK(media_type IN ('image/png','image/jpeg')),
  width INTEGER NOT NULL CHECK(width>0),
  height INTEGER NOT NULL CHECK(height>0),
  bytes INTEGER NOT NULL CHECK(bytes>0),
  upload_bytes INTEGER NOT NULL CHECK(upload_bytes>0),
  sha256 TEXT NOT NULL CHECK(length(sha256)=64),
  upload_sha256 TEXT NOT NULL CHECK(length(upload_sha256)=64),
  upload_id TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  bound_mid TEXT REFERENCES messages(mid),
  position INTEGER,
  CHECK((state='bound' AND bound_mid IS NOT NULL AND IFNULL(position,-1) BETWEEN 0 AND 3)
     OR (state!='bound' AND bound_mid IS NULL AND position IS NULL)));
CREATE UNIQUE INDEX IF NOT EXISTS images_bound_message_position ON images(bound_mid,position) WHERE bound_mid IS NOT NULL;

-- An upload in progress. Chunks are staged as private files, never in the ledger.
CREATE TABLE IF NOT EXISTS image_uploads(
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id),
  principal TEXT NOT NULL,
  media_type TEXT NOT NULL CHECK(media_type IN ('image/png','image/jpeg')),
  total_bytes INTEGER NOT NULL CHECK(total_bytes BETWEEN 1 AND 4194304),
  chunks INTEGER NOT NULL CHECK(chunks>0),
  state TEXT NOT NULL CHECK(state IN ('open','completed','expired')),
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS image_chunks(
  upload_id TEXT NOT NULL REFERENCES image_uploads(id),
  seq INTEGER NOT NULL CHECK(seq>=0),
  sha256 TEXT NOT NULL CHECK(length(sha256)=64),
  bytes INTEGER NOT NULL CHECK(bytes>0),
  PRIMARY KEY(upload_id,seq));

-- Delivery of a turn's images to the executor; separate from the turn state.
-- pending -> delivered | rejected | unconfirmed; unconfirmed -> delivered | rejected.
CREATE TABLE IF NOT EXISTS turn_image_delivery(
  turn_id TEXT PRIMARY KEY REFERENCES session_turns(id),
  state TEXT NOT NULL CHECK(state IN ('pending','delivered','rejected','unconfirmed')),
  reason TEXT NOT NULL DEFAULT '' CHECK(length(reason)<=256),
  updated_at TEXT NOT NULL);

CREATE TRIGGER IF NOT EXISTS image_identity BEFORE UPDATE ON images WHEN
  NEW.id IS NOT OLD.id OR NEW.session_id IS NOT OLD.session_id OR NEW.principal IS NOT OLD.principal OR
  NEW.media_type IS NOT OLD.media_type OR NEW.width IS NOT OLD.width OR NEW.height IS NOT OLD.height OR
  NEW.bytes IS NOT OLD.bytes OR NEW.upload_bytes IS NOT OLD.upload_bytes OR NEW.sha256 IS NOT OLD.sha256 OR
  NEW.upload_sha256 IS NOT OLD.upload_sha256 OR NEW.upload_id IS NOT OLD.upload_id OR
  NEW.created_at IS NOT OLD.created_at BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- A bound image stays bound to the same message at the same position.
CREATE TRIGGER IF NOT EXISTS image_bound_once BEFORE UPDATE OF state,bound_mid,position ON images WHEN
  OLD.state='bound' AND (NEW.state IS NOT OLD.state OR NEW.bound_mid IS NOT OLD.bound_mid OR NEW.position IS NOT OLD.position)
  BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- An image only binds inside its own session, to a message of the uploading principal.
CREATE TRIGGER IF NOT EXISTS image_binding_scope BEFORE UPDATE OF state ON images WHEN NEW.state='bound' AND NOT EXISTS(
  SELECT 1 FROM session_messages sm JOIN messages m ON m.mid=sm.mid
  WHERE sm.mid=NEW.bound_mid AND sm.session_id=NEW.session_id AND m."from"=NEW.principal)
  BEGIN SELECT RAISE(ABORT,'FORBIDDEN'); END;
-- Only unbound rows are reclaimed.
CREATE TRIGGER IF NOT EXISTS image_bound_kept BEFORE DELETE ON images WHEN OLD.state='bound'
  BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER IF NOT EXISTS image_delivery_start BEFORE INSERT ON turn_image_delivery WHEN NEW.state!='pending'
  BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER IF NOT EXISTS image_delivery_transition BEFORE UPDATE OF state ON turn_image_delivery WHEN NOT (
  (OLD.state='pending' AND NEW.state IN ('delivered','rejected','unconfirmed')) OR
  (OLD.state='unconfirmed' AND NEW.state IN ('delivered','rejected','unconfirmed')))
  BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
CREATE TRIGGER IF NOT EXISTS image_delivery_identity BEFORE UPDATE ON turn_image_delivery WHEN NEW.turn_id IS NOT OLD.turn_id
  BEGIN SELECT RAISE(ABORT,'CONFLICT'); END;
-- END SESSION IMAGES
INSERT INTO schema_migrations VALUES(1,'draft-1','2026-11-09T00:00:00Z');
PRAGMA user_version=1;
COMMIT;
