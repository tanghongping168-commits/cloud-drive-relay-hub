"""Reuse upstream discovery and filters, never the MAIN private resource DAO."""
from werkzeug.wsgi import ClosingIterator

from src.db.distribution import DistributionError
from src.db.tenant_resources import source_digest
from src.models.search_item import SearchResultItem
from src.services.share_source_service import validated_source_url
from src.services.shop_ticket_service import issue_tickets
from src.services import shop_search_capacity as capacity
from src.utils.netdisk_utils import attach_share_password


def normalize_keyword(keyword):
    if (not isinstance(keyword, str) or not 2 <= len(keyword.strip()) <= 80
            or any(ord(c) < 32 or ord(c) == 127 for c in keyword)):
        raise DistributionError("INVALID_ARGUMENT", "请输入 2 至 80 个字符的搜索词")
    keyword = keyword.strip()
    try:
        keyword.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT", "搜索词编码无效") from exc
    return keyword


def discover_batches(keyword, *, heartbeat=False):
    from src.services import search_service as search
    keyword = normalize_keyword(keyword)
    if search.check_input_keyword(keyword)[0]:
        raise DistributionError("KEYWORD_BLOCKED", "搜索内容不符合本站规则")
    namespace = "shop-upstream-only-v1"
    cached = search.get_cached_search_items(keyword, namespace=namespace)
    items = []
    if cached is not None:
        chunks = (cached,)
    else:
        chunks = search.iter_upstream_search_results(keyword, heartbeat=True) if heartbeat else search.iter_upstream_search_results(keyword)
    seen = set()
    try:
        for chunk in chunks:
            if chunk is None:
                yield None
                continue
            batch = []
            filtered = search.filter_results_by_frontend_netdisks(search.filter_results_by_title(search.filter_search_results(chunk), keyword))
            for raw in filtered:
                try:
                    item = SearchResultItem.from_item(raw)
                    if item.normalized_source_type == "internal":
                        continue
                    url, cloud = validated_source_url(attach_share_password(item.share_link, item.password), item.cloud_name or None)
                    key = source_digest(url)
                    title = " ".join(str(item.title).split())[:1024]
                    if key in seen:
                        continue
                    title.encode("utf-8")
                    seen.add(key)
                    item = SearchResultItem(source="other", title=title, share_link=url, cloud_name=cloud)
                    items.append(item)
                    batch.append({"source_url": url, "title": title, "cloud_name": cloud})
                except (DistributionError, TypeError, ValueError, UnicodeError):
                    continue
                if len(items) >= 50:
                    break
            if batch:
                yield batch
            if len(items) >= 50:
                break
    finally:
        close = getattr(chunks, "close", None)
        if close:
            close()
    if cached is None:
        search.set_cached_search_items(keyword, items, namespace=namespace)


def discover(keyword):
    return [item for batch in discover_batches(keyword) if batch for item in batch]


def search_shop(tenant_id, visitor, keyword, path=None, *, now=None):
    from src.services.public_access_service import admit_search
    keyword = normalize_keyword(keyword)
    with capacity.search_work():
        admit_search(tenant_id, visitor, path, now)
        items = discover(keyword)
        return issue_tickets(tenant_id, visitor, items, path, now=now)


def stream_shop(tenant_id, visitor, keyword, path=None, *, now=None):
    """Admit eagerly so authorization/budget failures keep their HTTP status."""
    from src.db.distribution import read_connection
    from src.services.public_access_service import admit_search
    from src.services.shop_ticket_service import visitor_ref
    import time
    keyword = normalize_keyword(keyword)
    lease = capacity.acquire()
    try:
        admit_search(tenant_id, visitor, path, now)
        batches = discover_batches(keyword, heartbeat=True)
    except BaseException:
        lease.close()
        raise

    def generate():
        try:
            for batch in batches:
                if batch is None:
                    with read_connection(path) as conn:
                        visitor_ref(conn, tenant_id, visitor, int(time.time() if now is None else now))
                    yield None
                else:
                    yield issue_tickets(tenant_id, visitor, batch, path, now=now)
        finally:
            try:
                close = getattr(batches, "close", None)
                if close:
                    close()
            finally:
                lease.close()
    # generator.close() alone does not enter a never-started generator's finally.
    return ClosingIterator(generate(), lease.close)
