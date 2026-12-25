"""Strict URL validation for distribution, without contacting a destination."""
import re
from urllib.parse import urlsplit, urlunsplit

from src.db.distribution import DistributionError
from src.utils.netdisk_utils import NETDISK_RULES, is_valid_resource_link, match_netdisk_link, extract_wukong_share_id


def validated_source_url(value, expected_cloud=None):
    if isinstance(value, str) and value.lower().startswith(("magnet:", "thunder:", "ed2k:")):
        cloud = match_netdisk_link(value)
        if (not 1 <= len(value) <= 4096 or re.search(r"[\x00-\x20\x7f]", value)
                or not is_valid_resource_link(value) or cloud not in {"磁力链接", "迅雷链接", "电驴链接"}
                or (expected_cloud and cloud != expected_cloud)):
            raise DistributionError("INVALID_SHARE_URL", "来源链接格式无效")
        return value, cloud
    return validated_share_url(value, expected_cloud)


def validated_share_url(value, expected_cloud=None):
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or re.search(r"[\x00-\x20\x7f]", value)
            or not is_valid_resource_link(value)):
        raise DistributionError("INVALID_SHARE_URL", "分享链接格式无效")
    value = value.strip()
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in {"https", "http"} or parts.port not in {None, 443, 80}:
            raise ValueError()
        host = parts.hostname.lower()
        if host.startswith("www."):
            host = host[4:]
        authority = "https://" + host + "/"
        cloud = next((name for name, pattern in NETDISK_RULES if re.fullmatch(pattern, authority, re.I)), None)
        if not cloud or (expected_cloud and cloud != expected_cloud):
            raise ValueError()
        normalized = urlunsplit(("https", parts.hostname.lower(), parts.path, parts.query, parts.fragment))
        # A hostname alone is not a share. Do not fetch provider home pages.
        if parts.path in {"", "/"} and not parts.fragment:
            raise ValueError()
        if match_netdisk_link(normalized) != cloud:
            raise ValueError()
        if cloud == "悟空网盘" and not extract_wukong_share_id(normalized):
            raise ValueError()
        return normalized, cloud
    except (ValueError, AttributeError, UnicodeError) as exc:
        raise DistributionError("INVALID_SHARE_URL", "分享链接不在允许的平台范围") from exc
