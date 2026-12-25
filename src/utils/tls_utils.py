"""Keep TLS verification working with libcurl on Windows Unicode paths."""
import hashlib
import os
from pathlib import Path
import tempfile

import certifi
from src.utils.process_lock import resource_lock

_IS_WINDOWS = os.name == "nt"


def get_curl_ca_bundle() -> str:
    """Use a content-addressed ASCII copy when libcurl cannot open the CA path."""
    source = Path(os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or certifi.where()).resolve()
    if not _IS_WINDOWS or str(source).isascii():
        return str(source)

    cache_root = Path(os.getenv("PAN_RELAY_CA_CACHE_DIR") or tempfile.gettempdir()).resolve()
    if not str(cache_root).isascii():
        raise RuntimeError("curl 证书缓存路径含非 ASCII 字符，请通过 PAN_RELAY_CA_CACHE_DIR 指定英文缓存目录")
    cache = cache_root / "pan-relay-ca"
    cache.mkdir(parents=True, exist_ok=True)
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    target = cache / f"cacert-{digest}.pem"
    # Readers on Windows may prevent replacement, so serialize publication and
    # recheck after locking rather than having every concurrent request replace it.
    with resource_lock("tls-ca:" + str(target), timeout=5):
        try:
            if target.read_bytes() == data:
                return str(target)
        except FileNotFoundError:
            pass

        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=cache, prefix="ca-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            os.replace(temporary, target)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return str(target)
