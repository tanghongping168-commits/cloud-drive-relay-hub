"""Shared input bounds for public HTTP and internal link probes."""
MAX_BATCH_ITEMS = 100
MAX_BATCH_BODY_BYTES = 512 * 1024


def valid_probe_fields(url, password=None, disk_type=None, force_refresh=False):
    if not (isinstance(url, str) and 1 <= len(url) <= 4096
            and (password is None or isinstance(password, str) and len(password) <= 256)
            and (disk_type is None or isinstance(disk_type, str) and len(disk_type) <= 64)
            and isinstance(force_refresh, bool)):
        return False
    try:
        for value in (url, password, disk_type):
            if value is not None:
                value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def valid_probe_item(item):
    if not isinstance(item, dict):
        return False
    for name, limit in (("url", 4096), ("share_link", 4096), ("password", 256), ("pwd", 256),
                        ("disk_type", 64), ("cloud_name", 64)):
        if name in item and item[name] is not None and (not isinstance(item[name], str) or len(item[name]) > limit):
            return False
    return valid_probe_fields(item.get("url") or item.get("share_link"),
                              item.get("password") or item.get("pwd"),
                              item.get("disk_type") or item.get("cloud_name"))
