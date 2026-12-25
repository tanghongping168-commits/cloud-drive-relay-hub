"""Keep compensating deletes durable even when the application database fails."""

import hashlib
import json
import logging
import os
from pathlib import Path
import uuid

from src.utils.process_lock import resource_lock

logger = logging.getLogger(__name__)


def _folder():
    from src.db.connection import SQLITE_DB_PATH
    folder = Path(SQLITE_DB_PATH).resolve().parent / "pending-cleanup"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def enqueue_cleanup(payload):
    data = {key: payload.get(key) for key in ("share_url", "file_id", "cloud_name", "account_id")}
    data["delete_local"] = payload.get("delete_local", True)
    content = json.dumps(data, ensure_ascii=False, sort_keys=True)
    path = _folder() / (hashlib.sha256(content.encode("utf-8")).hexdigest() + ".json")
    temporary = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def retry_pending_cleanup(limit=50, *, on_failure=None):
    from src.pan_operator import del_share
    cleaned = 0
    for path in sorted(_folder().glob("*.json"))[:limit]:
        try:
            with resource_lock("cleanup:" + path.name):
                if not path.exists():
                    continue
                payload = json.loads(path.read_text(encoding="utf-8"))
                if del_share(payload):
                    path.unlink()
                    cleaned += 1
                elif on_failure:
                    on_failure()
        except Exception as exc:
            logger.warning("补偿清理未完成，保留重试记录 %s: %s", path.name, exc)
            if on_failure:
                on_failure()
    return cleaned
