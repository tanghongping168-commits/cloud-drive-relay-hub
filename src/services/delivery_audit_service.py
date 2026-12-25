"""Read-only delivery/reservation/outbox audit; never silently repairs money."""
from src.db.distribution import read_connection
from src.db.wallets import _reconcile


def audit_deliveries(path=None):
    issues = []
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        ledger = _reconcile(conn)
        for row in conn.execute("""SELECT d.*,r.status AS reservation_status,r.cost_points AS reserved_cost,
                r.price_version AS reserved_version,r.request_digest AS reserved_digest,r.tenant_id AS reserved_tenant
                FROM deliveries d LEFT JOIN point_reservations r ON r.id=d.id"""):
            errors = []
            state = row["reservation_status"]
            if state and (row["reserved_tenant"] != row["request_tenant_id"] or row["reserved_digest"] != row["request_digest"]):
                errors.append("RESERVATION_OWNER_OR_DIGEST")
            if row["status"] == "succeeded" and row["mode"] == "agent":
                if (state not in {"captured", "reversed"} or row["payer_tenant_id"] != row["request_tenant_id"]
                        or row["beneficiary_tenant_id"] != row["request_tenant_id"]
                        or row["cost_points"] != row["reserved_cost"] or row["price_version"] != row["reserved_version"]):
                    errors.append("AGENT_CAPTURE_MISMATCH")
            elif row["status"] in {"succeeded", "failed"} and state not in {None, "released"}:
                errors.append("UNEXPECTED_RESERVATION_STATE")
            elif row["status"] in {"pending", "reconciliation"} and state in {"captured", "reversed"}:
                errors.append("CAPTURE_BEFORE_SUCCESS")
            if row["status"] in {"succeeded", "failed", "reconciliation"}:
                event = conn.execute("SELECT 1 FROM distribution_outbox WHERE event_type=? AND aggregate_id=? AND tenant_id=?",
                                     ("delivery." + row["status"], row["id"], row["request_tenant_id"])).fetchone()
                if not event:
                    errors.append("MISSING_OUTBOX")
            if errors:
                issues.append({"delivery_id": row["id"], "tenant_id": row["request_tenant_id"], "codes": errors})
        orphans = [r[0] for r in conn.execute("""SELECT r.id FROM point_reservations r
                    LEFT JOIN deliveries d ON d.id=r.id WHERE d.id IS NULL""")]
    return {"ok": ledger["ok"] and not issues and not orphans, "ledger": ledger,
            "delivery_issues": issues, "orphan_reservations": orphans}
