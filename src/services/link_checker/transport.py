"""Anonymous probe transport: vendor hosts, public pinned DNS and bounded bodies."""
import ipaddress
import re
import time
from urllib.parse import urlsplit, urlunsplit

import dns.exception
import dns.resolver
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.util.connection import create_connection
from src.utils.network_utils import public_unicast_address

MAX_URL_LENGTH = 4096
MAX_RESPONSE_BYTES = 512 * 1024


class ProbeBlocked(requests.RequestException):
    pass


def probe_hostname(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_URL_LENGTH
            or re.search(r"[\s\\<>\x00-\x1f\x7f]", value)):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or "@" in parsed.netloc
                or parsed.port not in {None, 80 if parsed.scheme == "http" else 443}):
            return None
        host = parsed.hostname
        if (not host or len(host) > 253 or not host.isascii()
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))):
            return None
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host
    except (ValueError, UnicodeError):
        pass
    return None


def matches_domains(host, domains):
    return bool(host and any(host == domain or host.endswith("." + domain) for domain in domains))


def public_addresses(host):
    addresses = []
    try:
        for kind in ("A", "AAAA"):
            try:
                answer = dns.resolver.resolve(host + ".", kind, lifetime=2, search=False)
            except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
                continue
            for record in answer:
                address = public_unicast_address(record.address)
                if str(address) not in addresses:
                    addresses.append(str(address))
                if len(addresses) > 16:
                    raise ProbeBlocked("Probe DNS response is excessive")
    except (dns.exception.DNSException, ValueError) as exc:
        raise ProbeBlocked("Probe DNS could not be validated") from exc
    if not addresses:
        raise ProbeBlocked("Probe DNS has no public address")
    return addresses


class _PublicConnection:
    def _new_conn(self):
        deadline = time.monotonic() + 8
        addresses = public_addresses(self.host)
        error = None
        for address in addresses[:4]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            timeout = min(3.05, remaining, self.timeout if isinstance(self.timeout, (float, int)) else 3.05)
            try:
                # Only this verified numeric address reaches socket creation; TLS/SNI keep self.host.
                return create_connection((address, self.port), timeout, source_address=self.source_address,
                                         socket_options=self.socket_options)
            except OSError as exc:
                error = exc
        raise NewConnectionError(self, "Public probe connection failed") from error


class _PublicHTTPConnection(_PublicConnection, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicConnection, HTTPSConnection):
    pass


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class ProbeAdapter(HTTPAdapter):
    def __init__(self, domains):
        self.domains = tuple(domains)
        super().__init__(pool_connections=4, pool_maxsize=1, max_retries=0)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _PublicHTTPPool, "https": _PublicHTTPSPool}

    def send(self, request, **kwargs):
        if (not matches_domains(probe_hostname(request.url), self.domains)
                or urlsplit(request.url).scheme != "https" or kwargs.get("verify") is False
                or any((kwargs.get("proxies") or {}).values())):
            raise ProbeBlocked("Probe destination is not allowed")
        kwargs["stream"] = True
        response = super().send(request, **kwargs)
        try:
            if response.status_code in {401, 403, 408, 425, 429} or response.status_code >= 500:
                raise ProbeBlocked("Probe server is temporarily unavailable")
            chunks = []
            length = 0
            for chunk in response.iter_content(16384):
                length += len(chunk)
                if length > MAX_RESPONSE_BYTES:
                    raise ProbeBlocked("Probe response exceeds size limit")
                chunks.append(chunk)
            response._content = b"".join(chunks)
            response._content_consumed = True
            return response
        finally:
            response.close()


class ProbeSession(requests.Session):
    def __init__(self, domains):
        super().__init__()
        # Do not import netrc credentials, proxy routing or cookie state from another visitor.
        self.trust_env = False
        self.max_redirects = 3
        self.mount("https://", ProbeAdapter(domains))
        self.mount("http://", ProbeAdapter(domains))

    def request(self, method, url, *args, **kwargs):
        parsed = urlsplit(url)
        if parsed.scheme == "http" and probe_hostname(url):
            url = urlunsplit(("https", parsed.hostname, parsed.path, parsed.query, parsed.fragment))
        return super().request(method, url, *args, **kwargs)
