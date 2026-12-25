"""Bounded reclamation of expired, unreferenced storefront metadata only."""
import time

from src.db.distribution import transaction

GRACE_SECONDS = 24 * 60 * 60
BATCH_SIZE = 200
INTERVAL_SECONDS = 60


def prune_expired(path=None, *, now=None, batch_size=BATCH_SIZE):
    """One atomic batch; callers own invocation, never an import-time scheduler."""
    if type(batch_size) is not int or not 1 <= batch_size <= BATCH_SIZE:
        raise ValueError("Metadata batch size must be an integer from 1 to 200")
    now = int(time.time() if now is None else now)
    cutoff = now - GRACE_SECONDS
    result = {"tickets_scanned": 0, "tickets_deleted": 0,
              "visitors_scanned": 0, "visitors_deleted": 0}
    with transaction(path) as conn:
        state = conn.execute("SELECT * FROM shop_metadata_scan WHERE singleton=1").fetchone()
        if state is None:
            raise RuntimeError("Metadata scan state missing; explicit migration required")
        # Scan by rowid, not oldest expiry: protected history cannot starve later rows.
        tickets = conn.execute("""SELECT rowid AS scan_id FROM search_tickets
            WHERE rowid>? ORDER BY rowid LIMIT ?""",
            (state["after_ticket_rowid"], batch_size)).fetchall()
        for row in tickets:
            result["tickets_deleted"] += conn.execute("""DELETE FROM search_tickets
                WHERE rowid=? AND expires_at<=? AND NOT EXISTS (
                    SELECT 1 FROM deliveries WHERE result_ref=search_tickets.token_hash)""",
                (row["scan_id"], cutoff)).rowcount
        visitors = conn.execute("""SELECT rowid AS scan_id FROM shop_visitors
            WHERE rowid>? ORDER BY rowid LIMIT ?""",
            (state["after_visitor_rowid"], batch_size)).fetchall()
        for row in visitors:
            result["visitors_deleted"] += conn.execute("""DELETE FROM shop_visitors
                WHERE rowid=? AND expires_at<=? AND NOT EXISTS (
                    SELECT 1 FROM search_tickets WHERE tenant_id=shop_visitors.tenant_id
                    AND visitor_ref=shop_visitors.token_hash) AND NOT EXISTS (
                    SELECT 1 FROM deliveries WHERE request_tenant_id=shop_visitors.tenant_id
                    AND visitor_ref=shop_visitors.token_hash)""",
                (row["scan_id"], cutoff)).rowcount
        result["tickets_scanned"], result["visitors_scanned"] = len(tickets), len(visitors)
        conn.execute("""UPDATE shop_metadata_scan SET after_ticket_rowid=?,
            after_visitor_rowid=? WHERE singleton=1""",
            (tickets[-1]["scan_id"] if len(tickets) == batch_size else 0,
             visitors[-1]["scan_id"] if len(visitors) == batch_size else 0))
        conn.execute("""DELETE FROM distribution_limits WHERE rowid IN (
            SELECT rowid FROM distribution_limits WHERE expires_at<? ORDER BY expires_at LIMIT ?
        )""", (now, batch_size))
    return result
