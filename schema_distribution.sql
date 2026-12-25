-- Explicit distribution migration. Never run as an app import side effect.
CREATE TABLE IF NOT EXISTS distribution_migrations (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS tenants (
  id TEXT PRIMARY KEY,
  slug TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK(kind IN ('main','agent')),
  status TEXT NOT NULL CHECK(status IN ('active','suspended','closed')),
  contact TEXT NOT NULL DEFAULT '',
  depleted_since INTEGER,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  CHECK((kind='main' AND id='MAIN') OR (kind='agent' AND id<>'MAIN'))
);
CREATE UNIQUE INDEX IF NOT EXISTS one_main_tenant ON tenants(kind) WHERE kind='main';
CREATE TABLE IF NOT EXISTS agent_users (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL UNIQUE REFERENCES tenants(id) CHECK(tenant_id<>'MAIN'),
  login_name TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
  auth_version TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS tenant_domains (
  id INTEGER PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  hostname TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK(kind IN ('main','managed','custom')),
  status TEXT NOT NULL CHECK(status IN ('pending_verification','verified','provisioning','active','failed','suspended','detached')),
  verification_digest TEXT,
  verified_at INTEGER,
  cert_expires_at INTEGER,
  status_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS pricing_rules (
  version INTEGER PRIMARY KEY,
  points_per_yuan INTEGER NOT NULL CHECK(typeof(points_per_yuan)='integer' AND points_per_yuan>0),
  delivery_cost_points INTEGER NOT NULL CHECK(typeof(delivery_cost_points)='integer' AND delivery_cost_points>0),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS point_accounts (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  kind TEXT NOT NULL CHECK(kind IN ('available','reserved','service','issuance','adjustment')),
  balance_points INTEGER NOT NULL DEFAULT 0 CHECK(typeof(balance_points)='integer'),
  version INTEGER NOT NULL DEFAULT 0,
  UNIQUE(tenant_id,kind),
  UNIQUE(tenant_id,id),
  CHECK(kind NOT IN ('available','reserved') OR balance_points>=0)
);
CREATE TABLE IF NOT EXISTS wallets (
  tenant_id TEXT PRIMARY KEY REFERENCES tenants(id),
  available_account_id TEXT NOT NULL UNIQUE REFERENCES point_accounts(id),
  reserved_account_id TEXT NOT NULL UNIQUE REFERENCES point_accounts(id),
  locked_reason TEXT NOT NULL DEFAULT '',
  CHECK(available_account_id<>reserved_account_id),
  FOREIGN KEY(tenant_id,available_account_id) REFERENCES point_accounts(tenant_id,id),
  FOREIGN KEY(tenant_id,reserved_account_id) REFERENCES point_accounts(tenant_id,id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_managed_domain_per_tenant ON tenant_domains(tenant_id) WHERE kind='managed';
CREATE TABLE IF NOT EXISTS agent_registrations (
  idempotency_key TEXT PRIMARY KEY,
  request_digest TEXT NOT NULL,
  user_id TEXT NOT NULL REFERENCES agent_users(id)
);
CREATE TABLE IF NOT EXISTS agent_sessions (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES agent_users(id),
  auth_version TEXT NOT NULL,
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_session_user ON agent_sessions(user_id);
CREATE TABLE IF NOT EXISTS agent_password_recovery (
  user_id TEXT PRIMARY KEY REFERENCES agent_users(id) ON DELETE CASCADE,
  token_hash TEXT NOT NULL UNIQUE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS distribution_limits (
  scope TEXT NOT NULL,
  identity TEXT NOT NULL,
  bucket INTEGER NOT NULL,
  hits INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  PRIMARY KEY(scope,identity,bucket)
);
CREATE INDEX IF NOT EXISTS idx_distribution_limit_expiry ON distribution_limits(expires_at);
CREATE TABLE IF NOT EXISTS agent_account_leases (
  account_id INTEGER PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  token TEXT NOT NULL UNIQUE,
  expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_account_requests (
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  idempotency_key TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  account_id INTEGER NOT NULL,
  PRIMARY KEY(tenant_id,idempotency_key)
);
CREATE TABLE IF NOT EXISTS agent_qr_authorizations (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id) CHECK(tenant_id<>'MAIN'),
  actor TEXT NOT NULL REFERENCES agent_users(id),
  session_hash TEXT NOT NULL REFERENCES agent_sessions(token_hash) ON DELETE CASCADE,
  request_key TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  cloud_name TEXT NOT NULL CHECK(cloud_name IN ('夸克网盘','UC网盘','阿里云盘')),
  account_name TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('creating','waiting','polling','ready','completed','failed','expired','cancelled')),
  sealed_state TEXT,
  credential_key_version TEXT,
  account_id INTEGER,
  error_code TEXT NOT NULL DEFAULT '',
  lease_token TEXT,
  lease_until INTEGER,
  poll_after INTEGER NOT NULL DEFAULT 0,
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(session_hash,request_key)
);
CREATE INDEX IF NOT EXISTS idx_agent_qr_expiry ON agent_qr_authorizations(expires_at,status);
CREATE INDEX IF NOT EXISTS idx_agent_qr_owner ON agent_qr_authorizations(tenant_id,status);
CREATE TABLE IF NOT EXISTS distribution_audit (
  id INTEGER PRIMARY KEY,
  actor TEXT NOT NULL,
  tenant_id TEXT REFERENCES tenants(id),
  action TEXT NOT NULL,
  target TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS point_journals (
  sequence INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  kind TEXT NOT NULL CHECK(kind IN ('recharge','reserve','capture','release','reversal','adjustment')),
  business_ref TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  price_version INTEGER REFERENCES pricing_rules(version),
  actor TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  UNIQUE(tenant_id,kind,business_ref)
);
CREATE TABLE IF NOT EXISTS point_entries (
  journal_id TEXT NOT NULL REFERENCES point_journals(id),
  account_id TEXT NOT NULL REFERENCES point_accounts(id),
  delta_points INTEGER NOT NULL CHECK(typeof(delta_points)='integer' AND delta_points<>0),
  PRIMARY KEY(journal_id,account_id)
);
CREATE INDEX IF NOT EXISTS idx_point_entries_account ON point_entries(account_id);
CREATE TABLE IF NOT EXISTS point_reservations (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  request_digest TEXT NOT NULL,
  cost_points INTEGER NOT NULL CHECK(typeof(cost_points)='integer' AND cost_points>0),
  price_version INTEGER NOT NULL REFERENCES pricing_rules(version),
  status TEXT NOT NULL CHECK(status IN ('reserved','captured','released','reversed')),
  reserve_journal_id TEXT NOT NULL UNIQUE REFERENCES point_journals(id),
  final_journal_id TEXT UNIQUE REFERENCES point_journals(id),
  reversal_journal_id TEXT UNIQUE REFERENCES point_journals(id)
);
CREATE TRIGGER IF NOT EXISTS point_journals_no_update BEFORE UPDATE ON point_journals BEGIN SELECT RAISE(ABORT,'journals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS point_journals_no_delete BEFORE DELETE ON point_journals BEGIN SELECT RAISE(ABORT,'journals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS point_entries_no_update BEFORE UPDATE ON point_entries BEGIN SELECT RAISE(ABORT,'entries are immutable'); END;
CREATE TRIGGER IF NOT EXISTS point_entries_no_delete BEFORE DELETE ON point_entries BEGIN SELECT RAISE(ABORT,'entries are immutable'); END;
CREATE TRIGGER IF NOT EXISTS pricing_no_update BEFORE UPDATE ON pricing_rules BEGIN SELECT RAISE(ABORT,'prices are versioned'); END;
CREATE TRIGGER IF NOT EXISTS pricing_no_delete BEFORE DELETE ON pricing_rules BEGIN SELECT RAISE(ABORT,'prices are versioned'); END;
CREATE TABLE IF NOT EXISTS shop_visitors (
  token_hash TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id) CHECK(tenant_id<>'MAIN'),
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  UNIQUE(tenant_id,token_hash)
);
CREATE INDEX IF NOT EXISTS idx_shop_visitors_expiry ON shop_visitors(expires_at);
CREATE TABLE IF NOT EXISTS search_tickets (
  token_hash TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  visitor_ref TEXT NOT NULL,
  source_url TEXT NOT NULL,
  source_key TEXT NOT NULL,
  cloud_name TEXT NOT NULL,
  title TEXT NOT NULL,
  source_state TEXT NOT NULL CHECK(source_state IN ('unknown','ok','bad','locked')),
  expires_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  FOREIGN KEY(tenant_id,visitor_ref) REFERENCES shop_visitors(tenant_id,token_hash)
);
CREATE INDEX IF NOT EXISTS idx_search_tickets_expiry ON search_tickets(expires_at);
CREATE TABLE IF NOT EXISTS transfer_jobs (
  id TEXT PRIMARY KEY,
  owner_tenant_id TEXT NOT NULL REFERENCES tenants(id),
  source_key TEXT NOT NULL,
  source_url TEXT NOT NULL,
  cloud_name TEXT NOT NULL,
  title TEXT NOT NULL,
  account_id INTEGER NOT NULL,
  credential_generation INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued','running','remote_done','succeeded','failed','reconciliation')),
  stage TEXT NOT NULL DEFAULT 'prepared' CHECK(stage IN ('prepared','remote_started','remote_done')),
  lease_token TEXT,
  lease_until INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0,
  remote_result TEXT,
  resource_id INTEGER,
  error_code TEXT,
  deadline INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_transfer_jobs_active ON transfer_jobs(
  owner_tenant_id,source_key,cloud_name
) WHERE status IN ('queued','running','remote_done','reconciliation');
CREATE INDEX IF NOT EXISTS idx_transfer_jobs_queue ON transfer_jobs(status,created_at);
CREATE INDEX IF NOT EXISTS idx_transfer_jobs_owner_time ON transfer_jobs(owner_tenant_id,created_at);
CREATE INDEX IF NOT EXISTS idx_transfer_jobs_leases ON transfer_jobs(status,lease_until,cloud_name,owner_tenant_id);
CREATE TABLE IF NOT EXISTS transfer_share_checks (
  job_id TEXT PRIMARY KEY REFERENCES transfer_jobs(id) ON DELETE CASCADE,
  attempts INTEGER NOT NULL CHECK(attempts BETWEEN 1 AND 3),
  retry_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS transfer_checkpoints (
  job_id TEXT NOT NULL REFERENCES transfer_jobs(id),
  phase TEXT NOT NULL CHECK(phase IN ('save_submitted','saved','share_prepared','share_submitted','share_completed')),
  owner_tenant_id TEXT NOT NULL REFERENCES tenants(id),
  account_id INTEGER NOT NULL,
  credential_generation INTEGER NOT NULL,
  evidence TEXT NOT NULL CHECK(length(evidence)<=16384),
  created_at INTEGER NOT NULL,
  PRIMARY KEY(job_id,phase)
);
CREATE TRIGGER IF NOT EXISTS transfer_checkpoints_no_update BEFORE UPDATE ON transfer_checkpoints
BEGIN SELECT RAISE(ABORT,'transfer evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS transfer_checkpoints_no_delete BEFORE DELETE ON transfer_checkpoints
BEGIN SELECT RAISE(ABORT,'transfer evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS transfer_checkpoints_no_replace BEFORE INSERT ON transfer_checkpoints
WHEN EXISTS(SELECT 1 FROM transfer_checkpoints WHERE job_id=NEW.job_id AND phase=NEW.phase)
BEGIN SELECT RAISE(ABORT,'transfer evidence is immutable'); END;
CREATE TABLE IF NOT EXISTS transfer_recovery_checks (
  job_id TEXT PRIMARY KEY REFERENCES transfer_jobs(id),
  status TEXT NOT NULL CHECK(status IN ('ready','running','recovered','manual')),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 8),
  next_probe_at INTEGER NOT NULL DEFAULT 0,
  lease_token TEXT,
  lease_until INTEGER,
  snapshot_digest TEXT NOT NULL,
  candidate_file_ids TEXT NOT NULL DEFAULT '[]' CHECK(length(candidate_file_ids)<=8192),
  error_code TEXT NOT NULL DEFAULT '',
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfer_recovery_due ON transfer_recovery_checks(status,next_probe_at,lease_until);
CREATE TABLE IF NOT EXISTS aliyun_transfer_receipts (
  job_id TEXT NOT NULL REFERENCES transfer_jobs(id),
  phase TEXT NOT NULL CHECK(phase IN ('context','copy_plan','copy_received','copy_completed','share_item','share_prepared','share_received')),
  item_key TEXT NOT NULL CHECK(length(item_key)<=256),
  owner_tenant_id TEXT NOT NULL REFERENCES tenants(id),
  account_id INTEGER NOT NULL,
  credential_generation INTEGER NOT NULL,
  evidence TEXT NOT NULL CHECK(length(evidence)<=16384),
  created_at INTEGER NOT NULL,
  PRIMARY KEY(job_id,phase,item_key)
);
CREATE TRIGGER IF NOT EXISTS aliyun_receipts_no_update BEFORE UPDATE ON aliyun_transfer_receipts
BEGIN SELECT RAISE(ABORT,'aliyun evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS aliyun_receipts_no_delete BEFORE DELETE ON aliyun_transfer_receipts
BEGIN SELECT RAISE(ABORT,'aliyun evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS aliyun_receipts_no_replace BEFORE INSERT ON aliyun_transfer_receipts
WHEN EXISTS(SELECT 1 FROM aliyun_transfer_receipts WHERE job_id=NEW.job_id AND phase=NEW.phase AND item_key=NEW.item_key)
BEGIN SELECT RAISE(ABORT,'aliyun evidence is immutable'); END;
CREATE TABLE IF NOT EXISTS transfer_remote_intents (
  job_id TEXT PRIMARY KEY REFERENCES transfer_jobs(id),
  owner_tenant_id TEXT NOT NULL REFERENCES tenants(id),
  account_id INTEGER NOT NULL,
  credential_generation INTEGER NOT NULL,
  provider_subject TEXT,
  created_at INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS transfer_intents_no_update BEFORE UPDATE ON transfer_remote_intents
BEGIN SELECT RAISE(ABORT,'remote intent is immutable'); END;
CREATE INDEX IF NOT EXISTS idx_remote_intents_account ON transfer_remote_intents(account_id,job_id);
CREATE TRIGGER IF NOT EXISTS transfer_intents_no_delete BEFORE DELETE ON transfer_remote_intents
BEGIN SELECT RAISE(ABORT,'remote intent is immutable'); END;
CREATE TRIGGER IF NOT EXISTS transfer_intents_no_replace BEFORE INSERT ON transfer_remote_intents
WHEN EXISTS(SELECT 1 FROM transfer_remote_intents WHERE job_id=NEW.job_id)
BEGIN SELECT RAISE(ABORT,'remote intent is immutable'); END;
CREATE TABLE IF NOT EXISTS transfer_remote_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL REFERENCES transfer_remote_intents(job_id),
  ref_kind TEXT NOT NULL CHECK(ref_kind IN ('id','path')),
  file_ref TEXT NOT NULL CHECK(length(file_ref) BETWEEN 1 AND 2048),
  provenance TEXT NOT NULL CHECK(provenance IN ('provider_response','listing_candidate')),
  name TEXT NOT NULL CHECK(length(name)<=1024),
  created_at INTEGER NOT NULL,
  UNIQUE(job_id,ref_kind,file_ref)
);
CREATE INDEX IF NOT EXISTS idx_remote_files_job ON transfer_remote_files(job_id,id);
CREATE TRIGGER IF NOT EXISTS transfer_files_no_update BEFORE UPDATE ON transfer_remote_files
BEGIN SELECT RAISE(ABORT,'remote files are immutable'); END;
CREATE TRIGGER IF NOT EXISTS transfer_files_no_delete BEFORE DELETE ON transfer_remote_files
BEGIN SELECT RAISE(ABORT,'remote files are immutable'); END;
CREATE TRIGGER IF NOT EXISTS transfer_files_no_replace BEFORE INSERT ON transfer_remote_files
WHEN EXISTS(SELECT 1 FROM transfer_remote_files WHERE id=NEW.id OR (job_id=NEW.job_id AND ref_kind=NEW.ref_kind AND file_ref=NEW.file_ref))
BEGIN SELECT RAISE(ABORT,'remote files are immutable'); END;
CREATE TABLE IF NOT EXISTS transfer_orphan_reviews (
  file_record_id INTEGER PRIMARY KEY REFERENCES transfer_remote_files(id),
  fingerprint TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('keep','absent','adopt','cleanup','deleted','not_deleted')),
  resource_id INTEGER REFERENCES resources(id) ON DELETE SET NULL,
  actor TEXT NOT NULL,
  reviewed_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS transfer_orphan_cleanup (
  file_record_id INTEGER PRIMARY KEY REFERENCES transfer_remote_files(id),
  status TEXT NOT NULL CHECK(status IN ('ready','running','reconciliation','deleted','cancelled')),
  stage TEXT NOT NULL CHECK(stage IN ('prepared','remote_started','remote_done')),
  approval_fingerprint TEXT NOT NULL,
  lease_token TEXT,
  lease_until INTEGER,
  error_code TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orphan_cleanup_queue ON transfer_orphan_cleanup(status,file_record_id);
CREATE TABLE IF NOT EXISTS transfer_intent_reviews (
  job_id TEXT PRIMARY KEY REFERENCES transfer_jobs(id),
  fingerprint TEXT NOT NULL,
  decision TEXT NOT NULL CHECK(decision IN ('keep','absent','locate')),
  actor TEXT NOT NULL,
  reviewed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_distribution_audit_action_target ON distribution_audit(action,target);
CREATE TABLE IF NOT EXISTS deliveries (
  id TEXT PRIMARY KEY,
  request_tenant_id TEXT NOT NULL REFERENCES tenants(id),
  visitor_ref TEXT NOT NULL,
  result_ref TEXT NOT NULL REFERENCES search_tickets(token_hash),
  idempotency_key TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  source_url TEXT NOT NULL,
  source_key TEXT NOT NULL,
  cloud_name TEXT NOT NULL,
  title TEXT NOT NULL,
  source_state TEXT NOT NULL CHECK(source_state IN ('unknown','ok','bad','locked')),
  status TEXT NOT NULL CHECK(status IN ('pending','succeeded','failed','reconciliation')),
  mode TEXT CHECK(mode IN ('agent','platform','original')),
  reason TEXT,
  beneficiary_tenant_id TEXT REFERENCES tenants(id),
  payer_tenant_id TEXT REFERENCES tenants(id),
  cost_points INTEGER NOT NULL DEFAULT 0 CHECK(cost_points>=0),
  price_version INTEGER REFERENCES pricing_rules(version),
  transfer_job_id TEXT REFERENCES transfer_jobs(id),
  resource_id INTEGER,
  result_url TEXT,
  replay_until INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  FOREIGN KEY(request_tenant_id,visitor_ref) REFERENCES shop_visitors(tenant_id,token_hash),
  UNIQUE(request_tenant_id,visitor_ref,idempotency_key),
  CHECK(status<>'succeeded' OR (result_url IS NOT NULL AND mode IS NOT NULL)),
  CHECK(mode='agent' OR (payer_tenant_id IS NULL AND cost_points=0))
);
CREATE INDEX IF NOT EXISTS idx_deliveries_job ON deliveries(transfer_job_id,status);
CREATE TABLE IF NOT EXISTS shop_visitor_days (
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  day INTEGER NOT NULL,
  started INTEGER NOT NULL CHECK(started>0),
  PRIMARY KEY(tenant_id,day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_deliveries_owner_status ON deliveries(request_tenant_id,status);
CREATE INDEX IF NOT EXISTS idx_deliveries_report_period ON deliveries(created_at,status,mode) WHERE request_tenant_id<>'MAIN';
CREATE INDEX IF NOT EXISTS idx_deliveries_owner_period ON deliveries(request_tenant_id,created_at,status,mode);
CREATE INDEX IF NOT EXISTS idx_point_journals_report_period ON point_journals(created_at) WHERE tenant_id<>'MAIN';
CREATE INDEX IF NOT EXISTS idx_point_journals_owner_period ON point_journals(tenant_id,created_at);
CREATE TABLE IF NOT EXISTS distribution_outbox (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  event_type TEXT NOT NULL,
  aggregate_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  published_at INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0,
  UNIQUE(event_type,aggregate_id)
);
CREATE TABLE IF NOT EXISTS agent_account_maintenance (
  account_id INTEGER PRIMARY KEY REFERENCES cloud_accounts(id) ON DELETE CASCADE,
  tenant_id TEXT NOT NULL REFERENCES tenants(id) CHECK(tenant_id<>'MAIN'),
  next_check_at INTEGER NOT NULL DEFAULT 0,
  lease_token TEXT,
  lease_until INTEGER,
  failures INTEGER NOT NULL DEFAULT 0 CHECK(failures>=0),
  attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
  last_result TEXT CHECK(last_result IN ('verified','invalid','deferred','error')),
  error_code TEXT,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_maintenance_due ON agent_account_maintenance(next_check_at,lease_until);
CREATE TABLE IF NOT EXISTS domain_checks (
  domain_id INTEGER PRIMARY KEY REFERENCES tenant_domains(id),
  generation TEXT NOT NULL,
  proof_valid_until INTEGER,
  next_check_at INTEGER NOT NULL DEFAULT 0,
  lease_token TEXT,
  lease_until INTEGER,
  error_code TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_domain_checks_due ON domain_checks(next_check_at,lease_until);
CREATE TABLE IF NOT EXISTS distribution_notifications (
  sequence INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE REFERENCES distribution_outbox(id),
  tenant_id TEXT NOT NULL REFERENCES tenants(id),
  event_type TEXT NOT NULL,
  title TEXT NOT NULL,
  severity TEXT NOT NULL CHECK(severity IN ('info','warning','error')),
  created_at INTEGER NOT NULL,
  read_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_distribution_notification_owner ON distribution_notifications(tenant_id,sequence DESC);
CREATE INDEX IF NOT EXISTS idx_distribution_notification_unread ON distribution_notifications(tenant_id) WHERE read_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_distribution_outbox_pending ON distribution_outbox(created_at,id) WHERE published_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_distribution_tenant_depletion ON tenants(depleted_since,id) WHERE kind='agent' AND status='active';
CREATE INDEX IF NOT EXISTS idx_distribution_domain_expiry ON tenant_domains(cert_expires_at,id) WHERE status='active';
CREATE TABLE IF NOT EXISTS distribution_outbox_failures (
  event_id TEXT PRIMARY KEY REFERENCES distribution_outbox(id),
  error_code TEXT NOT NULL,
  next_attempt_at INTEGER NOT NULL,
  quarantined INTEGER NOT NULL DEFAULT 0 CHECK(quarantined IN (0,1))
);
CREATE TRIGGER IF NOT EXISTS distribution_audit_notification AFTER INSERT ON distribution_audit
WHEN NEW.tenant_id IS NOT NULL AND NEW.action IN (
  'shop.created','account.inspect_failed','wallet.locked','points.reversed',
  'domain.active','domain.failed','domain.detached','domain.challenge_reset'
) BEGIN
  INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at)
  VALUES(lower(hex(randomblob(16))),NEW.tenant_id,NEW.action,'audit:'||NEW.id,json_object('target',NEW.target),unixepoch());
END;
CREATE TRIGGER IF NOT EXISTS distribution_credit_notification AFTER INSERT ON point_journals
WHEN NEW.kind IN ('recharge','adjustment') BEGIN
  INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at)
  VALUES(lower(hex(randomblob(16))),NEW.tenant_id,
    CASE WHEN NEW.kind='recharge' THEN 'wallet.recharged' ELSE 'wallet.adjusted' END,
    NEW.id,json_object('target',NEW.id),NEW.created_at);
END;
CREATE TRIGGER IF NOT EXISTS distribution_depletion_notification AFTER UPDATE OF depleted_since ON tenants
WHEN NEW.kind='agent' AND ((OLD.depleted_since IS NULL AND NEW.depleted_since IS NOT NULL)
  OR (OLD.depleted_since IS NOT NULL AND NEW.depleted_since IS NULL)) BEGIN
  INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at)
  VALUES(lower(hex(randomblob(16))),NEW.id,
    CASE WHEN NEW.depleted_since IS NULL THEN 'wallet.restored' ELSE 'wallet.depleted' END,
    lower(hex(randomblob(16))),json_object('target',NEW.id),unixepoch());
END;
CREATE TRIGGER IF NOT EXISTS distribution_low_points_notification AFTER UPDATE OF balance_points ON point_accounts
WHEN NEW.kind='available' AND NEW.tenant_id<>'MAIN'
  AND NEW.balance_points<(SELECT delivery_cost_points*10 FROM pricing_rules ORDER BY version DESC LIMIT 1)
  AND OLD.balance_points>=(SELECT delivery_cost_points*10 FROM pricing_rules ORDER BY version DESC LIMIT 1) BEGIN
  INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at)
  VALUES(lower(hex(randomblob(16))),NEW.tenant_id,'wallet.low',lower(hex(randomblob(16))),json_object('target',NEW.id),unixepoch());
END;
CREATE TABLE IF NOT EXISTS distribution_admin_actions (
  actor TEXT NOT NULL,
  request_key TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT NOT NULL,
  reason TEXT NOT NULL,
  result TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  PRIMARY KEY(actor,request_key)
);
CREATE TABLE IF NOT EXISTS resource_cleanup_proofs (
  resource_id INTEGER PRIMARY KEY REFERENCES resources(id),
  tenant_id TEXT NOT NULL REFERENCES tenants(id) CHECK(tenant_id<>'MAIN'),
  account_id INTEGER NOT NULL,
  credential_generation INTEGER NOT NULL,
  provider_subject TEXT,
  file_id TEXT NOT NULL,
  creation_job_id TEXT NOT NULL REFERENCES transfer_jobs(id),
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_cleanup_jobs (
  resource_id INTEGER PRIMARY KEY REFERENCES resource_cleanup_proofs(resource_id),
  tenant_id TEXT NOT NULL REFERENCES tenants(id) CHECK(tenant_id<>'MAIN'),
  status TEXT NOT NULL CHECK(status IN ('running','reconciliation','deleted')),
  stage TEXT NOT NULL CHECK(stage IN ('prepared','remote_started','remote_done')),
  lease_token TEXT,
  lease_until INTEGER,
  error_code TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cleanup_leases ON resource_cleanup_jobs(status,lease_until);
CREATE INDEX IF NOT EXISTS idx_cleanup_proofs_owner ON resource_cleanup_proofs(tenant_id,created_at,resource_id);
CREATE TABLE IF NOT EXISTS resource_cleanup_scan (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  after_resource_id INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO resource_cleanup_scan(singleton,after_resource_id) VALUES(1,0);
CREATE INDEX IF NOT EXISTS idx_cleanup_delivery_resource ON deliveries(resource_id,status,updated_at);
CREATE INDEX IF NOT EXISTS idx_cleanup_account_jobs ON transfer_jobs(account_id,status);
-- Bounded metadata housekeeping; historical delivery references never expire.
CREATE INDEX IF NOT EXISTS idx_metadata_delivery_result ON deliveries(result_ref);
CREATE INDEX IF NOT EXISTS idx_metadata_ticket_visitor ON search_tickets(tenant_id,visitor_ref);
CREATE TABLE IF NOT EXISTS shop_metadata_scan (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  after_ticket_rowid INTEGER NOT NULL DEFAULT 0 CHECK(after_ticket_rowid>=0),
  after_visitor_rowid INTEGER NOT NULL DEFAULT 0 CHECK(after_visitor_rowid>=0)
);
INSERT OR IGNORE INTO shop_metadata_scan(singleton) VALUES(1);
CREATE TABLE IF NOT EXISTS report_export_jobs (
  id TEXT PRIMARY KEY,
  creator_kind TEXT NOT NULL CHECK(creator_kind IN ('agent','admin')),
  creator_id TEXT NOT NULL,
  tenant_id TEXT REFERENCES tenants(id),
  dataset TEXT NOT NULL CHECK(dataset IN ('deliveries','ledger','actions')),
  options TEXT NOT NULL,
  request_key TEXT NOT NULL,
  request_digest TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('queued','running','ready','failed','cancelled')),
  snapshot_sequence INTEGER NOT NULL CHECK(snapshot_sequence>=0),
  lease_token TEXT,
  lease_until INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
  item_count INTEGER NOT NULL DEFAULT 0 CHECK(item_count>=0),
  byte_count INTEGER NOT NULL DEFAULT 0 CHECK(byte_count>=0),
  artifact_digest TEXT,
  error_code TEXT NOT NULL DEFAULT '',
  ready_at INTEGER,
  expires_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(creator_kind,creator_id,request_key),
  CHECK(creator_kind='admin' OR (tenant_id IS NOT NULL AND tenant_id<>'MAIN' AND dataset<>'actions')),
  CHECK(status<>'running' OR (lease_token IS NOT NULL AND lease_until IS NOT NULL)),
  CHECK(status<>'ready' OR (lease_token IS NOT NULL AND ready_at IS NOT NULL AND expires_at IS NOT NULL AND artifact_digest IS NOT NULL AND byte_count>0))
);
CREATE INDEX IF NOT EXISTS idx_report_export_owner ON report_export_jobs(creator_kind,creator_id);
CREATE INDEX IF NOT EXISTS idx_report_export_queue ON report_export_jobs(status,created_at,id);
CREATE TABLE IF NOT EXISTS report_export_attempts (
  token TEXT PRIMARY KEY,
  job_id TEXT NOT NULL REFERENCES report_export_jobs(id),
  started_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_report_attempt_job ON report_export_attempts(job_id);
CREATE TABLE IF NOT EXISTS report_export_scan (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  after_rowid INTEGER NOT NULL DEFAULT 0 CHECK(after_rowid>=0)
);
INSERT OR IGNORE INTO report_export_scan(singleton) VALUES(1);
CREATE TABLE IF NOT EXISTS report_export_reclamation (
  token TEXT PRIMARY KEY REFERENCES report_export_attempts(token),
  next_check_at INTEGER NOT NULL CHECK(typeof(next_check_at)='integer' AND next_check_at>=0),
  claim_token TEXT CHECK(claim_token IS NULL OR length(claim_token)=32)
);
CREATE INDEX IF NOT EXISTS idx_report_reclamation_due ON report_export_reclamation(next_check_at,token);
