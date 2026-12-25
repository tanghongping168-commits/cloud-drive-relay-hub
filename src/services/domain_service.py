"""Strict domain ownership lookup; certificate provisioning is not implied."""
from dataclasses import dataclass
import ipaddress
import re
import time
from urllib.parse import urlsplit

from src.db.distribution import DistributionError, read_connection


def normalize_hostname(value, allow_local=False):
    if not isinstance(value, str) or not value or value != value.strip():
        raise DistributionError("INVALID_DOMAIN", "请输入有效域名")
    if any(c in value for c in "/:@?#\\%") or any(c.isspace() for c in value):
        raise DistributionError("INVALID_DOMAIN", "域名不能包含协议、端口或路径")
    value = (value[:-1] if value.endswith(".") else value).lower()
    try:
        value = value.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise DistributionError("INVALID_DOMAIN", "域名格式无效") from exc
    if allow_local and value in {"localhost", "127.0.0.1"}:
        return value
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        raise DistributionError("INVALID_DOMAIN", "请使用域名而不是 IP 地址")
    labels = value.split(".")
    if len(value) > 253 or len(labels) < 2 or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in labels
    ) or labels[-1].isdigit():
        raise DistributionError("INVALID_DOMAIN", "域名格式无效")
    return value


def request_hostname(host):
    if not isinstance(host, str) or any(c.isspace() for c in host) or any(c in host for c in "/@?#\\%"):
        raise DistributionError("INVALID_HOST", "访问域名无效", 400)
    try:
        parsed = urlsplit("//" + host)
        if host.endswith(":") or (parsed.port is not None and not 1 <= parsed.port <= 65535):
            raise ValueError("port")
        return normalize_hostname(parsed.hostname, allow_local=True)
    except (ValueError, DistributionError) as exc:
        raise DistributionError("INVALID_HOST", "访问域名无效", 400) from exc


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    domain_id: int
    hostname: str
    status: str
    kind: str


def resolve_host(host, path=None, now=None):
    hostname = request_hostname(host)
    now = int(time.time()) if now is None else now
    with read_connection(path) as conn:
        row = conn.execute("""SELECT t.id,t.kind,t.status,d.id AS domain_id,d.hostname,
            d.kind AS domain_kind,d.cert_expires_at,c.proof_valid_until
            FROM tenant_domains d JOIN tenants t ON t.id=d.tenant_id
            LEFT JOIN domain_checks c ON c.domain_id=d.id
            WHERE d.hostname=? AND d.status='active'""", (hostname,)).fetchone()
    if not row:
        raise DistributionError("UNKNOWN_DOMAIN", "此域名尚未启用", 404)
    if row["status"] != "active":
        raise DistributionError("TENANT_SUSPENDED", "店铺暂停服务", 403)
    if (row["domain_kind"] == "custom" or row["proof_valid_until"] is not None) and (
            not row["proof_valid_until"] or row["proof_valid_until"] <= now
            or not row["cert_expires_at"] or row["cert_expires_at"] <= now):
        raise DistributionError("DOMAIN_NOT_READY", "域名验证或 HTTPS 已过期", 503)
    return TenantContext(row["id"], row["domain_id"], row["hostname"], row["status"], row["kind"])
