"""L01-L03: strict integer points bridge to the reviewed NeoCore models."""
from datetime import datetime, timezone
from decimal import Decimal

from src.utils.distribution_errors import DistributionError
from src.vendor.neocore_subset.money import CURRENCY_REGISTRY, CurrencyConfig, Money, RoundingRule
from src.vendor.neocore_subset.ledger_models import Entry, EntryType, Transaction

MAX_POINTS = 2**63 - 1
CURRENCY_REGISTRY["PTS"] = CurrencyConfig("PTS", 0, RoundingRule.HALF_EVEN)


def integer_points(value, positive=False):
    if type(value) is not int or abs(value) > MAX_POINTS or (positive and value <= 0):
        raise DistributionError("INVALID_POINTS", "积分必须是范围内的整数")
    return value


def validate_posting(journal_id, deltas, now):
    if not isinstance(deltas, dict) or len(deltas) < 2:
        raise DistributionError("UNBALANCED_POSTING", "账务分录不完整")
    entries = []
    for index, (account_id, delta) in enumerate(deltas.items()):
        if not isinstance(account_id, str) or not account_id or len(account_id) > 128:
            raise DistributionError("INVALID_POINTS", "积分账户无效")
        integer_points(delta)
        if delta == 0:
            raise DistributionError("INVALID_POINTS", "分录不可为零")
        entries.append(Entry(
            id=f"{journal_id}:{index}", account_id=account_id,
            entry_type=EntryType.DEBIT if delta > 0 else EntryType.CREDIT,
            amount=Money(Decimal(abs(delta)), "PTS"), transaction_id=journal_id,
            created_at=datetime.fromtimestamp(now, timezone.utc),
        ))
    if sum(deltas.values()) != 0:
        raise DistributionError("UNBALANCED_POSTING", "积分分录不平衡")
    # The upstream immutable model independently validates links and balance.
    return Transaction(id=journal_id, idempotency_key=journal_id, description="Point posting",
                       entries=tuple(entries), created_at=datetime.fromtimestamp(now, timezone.utc), metadata={})
