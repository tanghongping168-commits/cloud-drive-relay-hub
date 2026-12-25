"""Bounded, resumable envelope rotation; never changes cloud credentials."""
import re
import time

from src.db.distribution import DistributionError, read_connection, transaction
from src.db.main_credentials import credential_payload
from src.services.credential_vault import CredentialVault


def rotate_page(path=None, *, actor="credential-audit", after=0, batch_size=20, apply=False, vault=None, now=None,
                include_main=False):
    if (not isinstance(actor, str) or not re.fullmatch(r"[a-zA-Z0-9_:@.-]{1,128}", actor)
            or type(after) is not int or not 0 <= after < 2**63
            or type(batch_size) is not int or not 1 <= batch_size <= 50 or type(apply) is not bool
            or type(include_main) is not bool):
        raise DistributionError("INVALID_ARGUMENT", "换钥参数无效")
    vault = vault or CredentialVault.configured()
    now = int(time.time() if now is None else now)
    scope = "1=1" if include_main else "tenant_id<>'MAIN'"
    with read_connection(path) as conn:
        identities = [r[0] for r in conn.execute(f"SELECT id FROM cloud_accounts WHERE {scope} AND id>? ORDER BY id LIMIT ?",
                                               (after, batch_size))]
    report = {"mode": "apply" if apply else "dry_run", "scanned": len(identities), "rotated": 0,
              "eligible": 0, "unchanged": 0, "busy": [], "errors": [], "next_after": identities[-1] if len(identities) == batch_size else None}
    # One account per transaction keeps the writer lock bounded and makes a
    # stopped run resumable. Busy/error IDs must be retried from cursor zero.
    for identity in identities:
        connection = transaction if apply else read_connection
        with connection(path) as conn:
            if not apply:
                conn.execute("BEGIN")
            row = conn.execute(f"SELECT * FROM cloud_accounts WHERE id=? AND {scope}", (identity,)).fetchone()
            if not row:
                continue
            if conn.execute("SELECT 1 FROM agent_account_leases WHERE account_id=? AND expires_at>?", (identity, now)).fetchone():
                report["busy"].append(identity)
                continue
            try:
                legacy_main = row["tenant_id"] == "MAIN" and row["credential_key_version"] is None
                if legacy_main:
                    try:
                        payload = credential_payload(row["credential"], row["extra_data"])
                    except (ValueError, TypeError, RecursionError):
                        report["errors"].append({"account_id": identity, "code": "INVALID_LEGACY_CREDENTIAL"})
                        continue
                else:
                    payload = vault.decrypt(row)
                if row["credential_key_version"] == vault.active:
                    report["unchanged"] += 1
                    continue
                report["eligible"] += 1
                if apply:
                    if legacy_main:
                        conn.execute("PRAGMA secure_delete=ON")
                    encrypted, version = vault.encrypt(row["tenant_id"], identity, row["credential_generation"], payload)
                    changed = conn.execute("""UPDATE cloud_accounts SET credential=?,extra_data=NULL,credential_key_version=?
                        WHERE id=? AND tenant_id=? AND credential_generation=? AND credential=? AND credential_key_version IS ?""",
                        (encrypted, version, identity, row["tenant_id"], row["credential_generation"], row["credential"], row["credential_key_version"])).rowcount
                    if changed != 1:
                        raise DistributionError("ACCOUNT_CHANGED", "账号已变化，请重新核对", 409)
                    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'account.key_rotated',?)",
                                 (actor, row["tenant_id"], str(identity)))
                    report["rotated"] += 1
            except DistributionError as exc:
                # Only credential decoding can fail before any write. Any later
                # failure must roll back this account, including its audit row.
                if exc.code != "CREDENTIAL_UNAVAILABLE":
                    raise
                report["errors"].append({"account_id": identity, "code": "CREDENTIAL_UNAVAILABLE"})
    report["ok"] = not report["busy"] and not report["errors"]
    with read_connection(path) as conn:
        pending=conn.execute("""SELECT count(*) FROM agent_qr_authorizations WHERE sealed_state IS NOT NULL
            AND credential_key_version<>? AND expires_at>? AND status IN ('creating','waiting','polling','ready')""",(vault.active,now)).fetchone()[0]
    report["qr_sessions_using_old_keys"]=pending
    report["ok"]=report["ok"] and pending==0
    return report


def purge_migrated_cookie_table(path):
    """Remove the legacy duplicate only after all MAIN rows have been sealed."""
    with transaction(path) as conn:
        if conn.execute("SELECT 1 FROM cloud_accounts WHERE tenant_id='MAIN' AND credential_key_version IS NULL").fetchone():
            raise DistributionError("MAIN_CREDENTIAL_MIGRATION_REQUIRED", "请先完成总站凭证迁移", 409)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookie_config'").fetchone():
            return
        if not conn.execute("SELECT 1 FROM system_config WHERE config_key='migration_cookie_config_v1'").fetchone():
            if conn.execute("SELECT 1 FROM cookie_config LIMIT 1").fetchone():
                raise DistributionError("LEGACY_COOKIE_MIGRATION_REQUIRED", "请先导入旧账号表", 409)
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("DELETE FROM cookie_config")
