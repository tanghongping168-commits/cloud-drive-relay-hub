"""Tenant domain lifecycle; DNS via dnspython, certificates via the TLS ingress.

The ingress asks a separate loopback-only service before issuance. Business
routing still checks proof and certificate expiry on every request.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import secrets
import socket
import sqlite3
import ssl
import time

from src.db.distribution import DistributionError, read_connection, transaction
from src.services.domain_service import normalize_hostname
from src.utils.network_utils import public_unicast_address

PROOF_SECONDS = 86400
CHECK_SECONDS = 21600
LEASE_SECONDS = 300
MAX_CUSTOM_DOMAINS = 5
RESERVED_SUFFIXES = ("localhost", "local", "internal", "test", "invalid", "example", "home.arpa", "onion")


def public_hostname(value):
    host = normalize_hostname(value)
    if len(host) > 240 or any(host == suffix or host.endswith("." + suffix) for suffix in RESERVED_SUFFIXES):
        raise DistributionError("INVALID_DOMAIN", "请使用公开注册的域名")
    return host


@dataclass(frozen=True)
class DomainPolicy:
    managed_root: str
    ingress_ips: tuple

    @classmethod
    def configured(cls, config):
        try:
            root = public_hostname(config.get("DISTRIBUTION_MANAGED_DOMAIN", ""))
            values = config.get("DISTRIBUTION_INGRESS_IPS", "")
            values = values.split(",") if isinstance(values, str) else values
            ips = tuple(sorted({str(public_unicast_address(v.strip())) for v in values}))
            if not 1 <= len(ips) <= 8:
                raise ValueError("Public ingress addresses required")
        except (TypeError, ValueError, AttributeError, DistributionError) as exc:
            raise DistributionError("DOMAIN_CONFIGURATION", "域名入口配置尚未完成", 503) from exc
        return cls(root, ips)


def _now(now):
    return int(time.time()) if now is None else int(now)


def _secret(secret):
    if not isinstance(secret, str) or len(secret) < 32:
        raise DistributionError("DOMAIN_CONFIGURATION", "域名验证密钥尚未配置", 503)


def _challenge(row, secret):
    _secret(secret)
    message = json.dumps([row["tenant_id"], row["hostname"], row["generation"]], separators=(",", ":"))
    return "pan-verify=" + hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _agent(conn, tenant_id, actor):
    row = conn.execute("""SELECT 1 FROM agent_users u JOIN tenants t ON t.id=u.tenant_id
        WHERE u.id=? AND u.tenant_id=? AND u.status='active' AND t.status='active' AND t.kind='agent'""",
        (actor, tenant_id)).fetchone()
    if not row:
        raise DistributionError("FORBIDDEN", "没有操作权限", 403)


def _row(conn, tenant_id, domain_id):
    row = conn.execute("""SELECT d.*,c.generation,c.proof_valid_until,c.next_check_at,
        c.lease_until,c.lease_token,c.error_code FROM tenant_domains d
        LEFT JOIN domain_checks c ON c.domain_id=d.id WHERE d.id=? AND d.tenant_id=?""",
        (domain_id, tenant_id)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "域名不存在", 404)
    return row


def _view(row, secret):
    result = {name: row[name] for name in ("id", "hostname", "kind", "status", "status_reason", "cert_expires_at")}
    result["status_reason"] = row["error_code"] or result["status_reason"]
    result.update(proof_valid_until=row["proof_valid_until"], next_check_at=row["next_check_at"])
    result["txt_name"] = "_pan-relay." + row["hostname"] if row["kind"] == "custom" else None
    result["txt_value"] = None
    if row["kind"] == "custom" and row["generation"] and row["status"] != "detached":
        value = _challenge(row, secret)
        if hmac.compare_digest(hashlib.sha256(value.encode()).hexdigest(), row["verification_digest"] or ""):
            result["txt_value"] = value
    return result


def list_domains(tenant_id, actor, secret, path=None):
    with read_connection(path) as conn:
        _agent(conn, tenant_id, actor)
        ids = conn.execute("SELECT id FROM tenant_domains WHERE tenant_id=? ORDER BY kind,id", (tenant_id,)).fetchall()
        return [_view(_row(conn, tenant_id, r[0]), secret) for r in ids]


def add_domain(tenant_id, actor, hostname, secret, policy, path=None, now=None):
    host, now = public_hostname(hostname), _now(now)
    _secret(secret)
    if host == policy.managed_root or host.endswith("." + policy.managed_root):
        raise DistributionError("RESERVED_DOMAIN", "平台域名不能作为自有域名绑定", 409)
    try:
        with transaction(path) as conn:
            _agent(conn, tenant_id, actor)
            existing = conn.execute("SELECT * FROM tenant_domains WHERE hostname=?", (host,)).fetchone()
            if existing:
                if existing["tenant_id"] != tenant_id or existing["kind"] != "custom":
                    raise DistributionError("DOMAIN_IN_USE", "域名已被占用", 409)
                # Same-host retries never rotate an existing DNS proof.
                if existing["status"] != "detached":
                    return _view(_row(conn, tenant_id, existing["id"]), secret)
            count = conn.execute("SELECT count(*) FROM tenant_domains WHERE tenant_id=? AND kind='custom' AND status<>'detached'", (tenant_id,)).fetchone()[0]
            if count >= MAX_CUSTOM_DOMAINS:
                raise DistributionError("DOMAIN_LIMIT", "自有域名数量已达上限", 409)
            if existing:
                domain_id = existing["id"]
            else:
                domain_id = conn.execute("INSERT INTO tenant_domains(tenant_id,hostname,kind,status) VALUES(?,?,'custom','pending_verification')", (tenant_id, host)).lastrowid
            _reset(conn, domain_id, secret, now)
            _audit(conn, actor, tenant_id, "domain.added", domain_id)
            return _view(_row(conn, tenant_id, domain_id), secret)
    except sqlite3.IntegrityError as exc:
        if "tenant_domains.hostname" in str(exc):
            raise DistributionError("DOMAIN_IN_USE", "域名已被占用", 409) from exc
        raise


def _reset(conn, domain_id, secret, now):
    conn.execute("""INSERT INTO domain_checks(domain_id,generation,updated_at) VALUES(?,?,?)
        ON CONFLICT(domain_id) DO UPDATE SET generation=excluded.generation,proof_valid_until=NULL,
        next_check_at=0,lease_token=NULL,lease_until=NULL,error_code=NULL,updated_at=excluded.updated_at""",
        (domain_id, secrets.token_hex(16), now))
    row = conn.execute("SELECT d.*,c.generation FROM tenant_domains d JOIN domain_checks c ON c.domain_id=d.id WHERE d.id=?", (domain_id,)).fetchone()
    digest = hashlib.sha256(_challenge(row, secret).encode()).hexdigest()
    conn.execute("""UPDATE tenant_domains SET status='pending_verification',verification_digest=?,
        verified_at=NULL,cert_expires_at=NULL,status_reason='' WHERE id=?""", (digest, domain_id))


def _audit(conn, actor, tenant_id, action, domain_id):
    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,?,?)", (actor, tenant_id, action, str(domain_id)))


def reset_challenge(tenant_id, actor, domain_id, secret, path=None, now=None):
    _secret(secret)
    with transaction(path) as conn:
        _agent(conn, tenant_id, actor)
        row = _row(conn, tenant_id, domain_id)
        if row["kind"] != "custom" or row["status"] == "detached":
            raise DistributionError("FORBIDDEN", "不能重置此域名", 403)
        _reset(conn, domain_id, secret, _now(now))
        _audit(conn, actor, tenant_id, "domain.challenge_reset", domain_id)
        return _view(_row(conn, tenant_id, domain_id), secret)


def detach_domain(tenant_id, actor, domain_id, path=None):
    with transaction(path) as conn:
        _agent(conn, tenant_id, actor)
        row = _row(conn, tenant_id, domain_id)
        if row["kind"] != "custom":
            raise DistributionError("FORBIDDEN", "默认域名不能解绑", 403)
        if row["status"] == "detached":
            return
        conn.execute("UPDATE tenant_domains SET status='detached',verification_digest=NULL,verified_at=NULL,cert_expires_at=NULL,status_reason='' WHERE id=?", (domain_id,))
        conn.execute("UPDATE domain_checks SET generation=?,proof_valid_until=NULL,lease_token=NULL,lease_until=NULL WHERE domain_id=?", (secrets.token_hex(16), domain_id))
        _audit(conn, actor, tenant_id, "domain.detached", domain_id)


def schedule_check(tenant_id, actor, domain_id, path=None, now=None):
    with transaction(path) as conn:
        _agent(conn, tenant_id, actor)
        row = _row(conn, tenant_id, domain_id)
        if row["kind"] != "custom" or row["status"] == "detached":
            raise DistributionError("FORBIDDEN", "此域名不能执行验证", 403)
        now = _now(now)
        if row["lease_until"] and row["lease_until"] > now:
            raise DistributionError("DOMAIN_BUSY", "域名正在验证", 409)
        conn.execute("UPDATE domain_checks SET next_check_at=?,error_code=NULL WHERE domain_id=?", (now, domain_id))
        return {"id": domain_id, "status": row["status"], "queued": True}


class DNSUnavailable(Exception):
    pass


class PublicDNS:
    def records(self, host, kind):
        import dns.exception
        import dns.resolver
        resolver = dns.resolver.Resolver()
        resolver.timeout, resolver.lifetime = 2, 5
        try:
            answer = resolver.resolve(host + ".", kind, search=False)
            if len(answer) > 32:
                raise DNSUnavailable()
            if kind == "TXT":
                return [b"".join(record.strings).decode("ascii", errors="replace") for record in answer]
            return [record.to_text().rstrip(".") for record in answer]
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []
        except dns.exception.DNSException as exc:
            raise DNSUnavailable() from exc


def certificate_expiry(host, address):
    # Address is already resolved, public, and on the operator's allowlist.
    # Never resolve the user hostname again inside the TLS connection.
    address = str(public_unicast_address(address))
    context = ssl.create_default_context()
    with socket.create_connection((address, 443), timeout=8) as raw:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            return int(ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"]))


def tls_permission(hostname, path=None, now=None):
    try:
        hostname = public_hostname(hostname)
    except DistributionError:
        return False
    now = _now(now)
    with read_connection(path) as conn:
        row = conn.execute("""SELECT d.kind,d.status,c.proof_valid_until FROM tenant_domains d
            JOIN tenants t ON t.id=d.tenant_id LEFT JOIN domain_checks c ON c.domain_id=d.id
            WHERE d.hostname=? AND t.status='active'""", (hostname,)).fetchone()
        return bool(row and row["kind"] == "custom" and row["status"] in {"verified", "provisioning", "active"}
                    and row["proof_valid_until"] and row["proof_valid_until"] > now)


def run_one(policy, path=None, now=None, dns=None, probe=None):
    now, dns, probe = _now(now), dns or PublicDNS(), probe or certificate_expiry
    started = time.monotonic()
    clock = lambda: now + int(time.monotonic() - started)
    with transaction(path) as conn:
        row = conn.execute("""SELECT d.*,c.generation,c.proof_valid_until FROM domain_checks c
            JOIN tenant_domains d ON d.id=c.domain_id JOIN tenants t ON t.id=d.tenant_id
            WHERE d.kind IN ('custom','managed') AND d.status NOT IN ('detached','suspended') AND t.status='active'
            AND c.next_check_at<=? AND (c.lease_until IS NULL OR c.lease_until<=?)
            ORDER BY c.next_check_at,d.id LIMIT 1""", (now, now)).fetchone()
        if not row:
            return None
        # Bounded across processes, not just the current Python worker.
        if conn.execute("SELECT count(*) FROM domain_checks WHERE lease_until>?", (now,)).fetchone()[0] >= 2:
            return None
        row, token = dict(row), secrets.token_hex(16)
        conn.execute("UPDATE domain_checks SET lease_token=?,lease_until=?,attempts=attempts+1 WHERE domain_id=?", (token, now + LEASE_SECONDS, row["id"]))
    try:
        if row["kind"] == "managed":
            matched = row["hostname"].endswith("." + policy.managed_root) and row["hostname"].count(".") == policy.managed_root.count(".") + 1
        else:
            proofs = dns.records("_pan-relay." + row["hostname"], "TXT")
            matched = any(hmac.compare_digest(hashlib.sha256(v.encode()).hexdigest(), row["verification_digest"] or "") for v in proofs)
        addresses = []
        if matched:
            addresses = dns.records(row["hostname"], "A") + dns.records(row["hostname"], "AAAA")
        try:
            targets = sorted({str(public_unicast_address(value)) for value in addresses})
        except ValueError:
            targets = []
        good = 1 <= len(addresses) <= 8 and bool(targets) and all(value in policy.ingress_ips for value in targets)
        error = None if matched and good else "TXT_MISMATCH" if not matched else "DNS_TARGET_MISMATCH"
        if error:
            saved = _finish(row, token, "failed", error, path, clock(), proof=None)
            return {"id": row["id"], "result": error if saved else "STALE_CHECK"}
        # Commit proof before starting TLS: the ingress ask can now authorize the
        # first handshake without requiring an already-active certificate.
        prior_active = row["status"] == "active" and (row["cert_expires_at"] or 0) > clock()
        status = "active" if prior_active else "provisioning"
        previous_expiry = row["cert_expires_at"] if prior_active else None
        if not _finish(row, token, status, None, path, clock(), proof=now + PROOF_SECONDS, expiry=previous_expiry, keep_lease=True):
            return {"id": row["id"], "result": "STALE_CHECK"}
        try:
            expiries = []
            for address in targets:
                # Never hold a database lock over TLS, but stop new calls after observed revocation.
                if not _probe_authorized(row, token, path, clock()):
                    return {"id": row["id"], "result": "STALE_CHECK"}
                expiries.append(probe(row["hostname"], address))
            if any(type(expiry) is not int or expiry <= clock() + 300 for expiry in expiries):
                raise ValueError("Certificate expires too soon")
            expiry = min(expiries)
        except (OSError, ValueError, KeyError):
            saved = _finish(row, token, status, "TLS_PENDING", path, clock(), proof=now + PROOF_SECONDS, expiry=previous_expiry)
            return {"id": row["id"], "result": "TLS_PENDING" if saved else "STALE_CHECK"}
        saved = _finish(row, token, "active", None, path, clock(), proof=now + PROOF_SECONDS, expiry=expiry)
        return {"id": row["id"], "result": "ACTIVE" if saved else "STALE_CHECK"}
    except (DNSUnavailable, OSError, ValueError, UnicodeError):
        # A resolver outage is not evidence that ownership was lost. Existing
        # proof expires independently; no indefinitely extended authorization.
        saved = _finish(row, token, None, "DNS_UNAVAILABLE", path, clock())
        return {"id": row["id"], "result": "DNS_UNAVAILABLE" if saved else "STALE_CHECK"}


def _probe_authorized(row, token, path, now):
    with read_connection(path) as conn:
        return conn.execute("""SELECT 1 FROM domain_checks c
            JOIN tenant_domains d ON d.id=c.domain_id JOIN tenants t ON t.id=d.tenant_id
            WHERE c.domain_id=? AND c.generation=? AND c.lease_token=? AND c.lease_until>?
            AND c.proof_valid_until>? AND t.status='active'
            AND d.status IN ('verified','provisioning','active')""",
            (row["id"], row["generation"], token, now, now)).fetchone() is not None


def _finish(row, token, status, error, path, now, proof=None, expiry=None, keep_lease=False):
    with transaction(path) as conn:
        current = conn.execute("""SELECT d.status,t.status AS tenant_status,c.* FROM domain_checks c
            JOIN tenant_domains d ON d.id=c.domain_id JOIN tenants t ON t.id=d.tenant_id
            WHERE c.domain_id=?""", (row["id"],)).fetchone()
        if not current or current["lease_token"] != token or not current["lease_until"] or current["lease_until"] <= now:
            return False
        if current["generation"] != row["generation"] or current["status"] in {"detached", "suspended"} or current["tenant_status"] != "active":
            return False
        if status:
            conn.execute("UPDATE tenant_domains SET status=?,status_reason=?,verified_at=?,cert_expires_at=? WHERE id=?",
                         (status, error or "", now if proof else None, expiry, row["id"]))
            conn.execute("UPDATE domain_checks SET proof_valid_until=? WHERE domain_id=?", (proof, row["id"]))
        delay = CHECK_SECONDS if status == "active" and not error else 60 if status == "provisioning" else 300
        conn.execute("""UPDATE domain_checks SET error_code=?,next_check_at=?,updated_at=?,
            lease_token=?,lease_until=? WHERE domain_id=?""",
            (error, now + delay, now, token if keep_lease else None, current["lease_until"] if keep_lease else None, row["id"]))
        if status and status != current["status"]:
            _audit(conn, "system:domain-worker", row["tenant_id"], "domain." + status, row["id"])
        return True
