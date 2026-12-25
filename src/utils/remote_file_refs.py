"""Bound result references without truncating native Xunlei file groups."""
import re

LEGACY_REFERENCE_LIMIT = 8192
MAX_XUNLEI_FILES = 1000
MAX_XUNLEI_ID_LENGTH = 256
MAX_XUNLEI_REFERENCE_LENGTH = MAX_XUNLEI_FILES * MAX_XUNLEI_ID_LENGTH + MAX_XUNLEI_FILES - 1


def valid_result_reference(value, cloud):
    if not isinstance(value, str) or not value:
        return False
    if len(value) <= LEGACY_REFERENCE_LIMIT:
        # Preserve the existing small-result contracts for all eight adapters.
        return True
    if cloud != "迅雷网盘" or len(value) > MAX_XUNLEI_REFERENCE_LENGTH:
        return False
    files = value.split(",")
    return (1 <= len(files) <= MAX_XUNLEI_FILES and len(set(files)) == len(files)
            and all(re.fullmatch(r"[A-Za-z0-9_-]{1,256}", identity) is not None
                    and identity.lower() not in {"0", "root"} for identity in files))
