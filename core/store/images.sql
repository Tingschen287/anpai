-- Session images. Additive only: applied on every open (Store attaches
-- core.store.images.ImageLedger), so user_version and schema_migrations stay at
-- 4 and a build without images still opens the ledger. The same block lives in
-- contracts/store.sql between BEGIN/END SESSION IMAGES.
--
-- One row per uploaded image. Files are content-addressed under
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
