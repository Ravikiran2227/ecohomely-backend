"""PostgreSQL returns SUM() of a BigInteger column as Decimal, which the JSON reply would send as text ("25000").
SQLite returns int, so this is checked with a session that answers like PostgreSQL."""
from decimal import Decimal

from app.wallet.router import balance


class _PostgresSums:
    def scalar(self, _query: object) -> Decimal:
        return Decimal("25000")


def test_balance_amounts_are_whole_numbers() -> None:
    assert {key: type(value) for key, value in balance(_PostgresSums(), "w-1").items()} == dict.fromkeys(  # type: ignore[arg-type]
        ("earned_minor", "tips_minor", "paid_minor", "pending_minor", "available_minor"), int)
