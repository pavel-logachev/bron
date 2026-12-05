from decimal import Decimal
from pathlib import Path

from scripts import economics


def test_break_even_accounts_for_fees_on_existing_bookings():
    result = economics.calculate()
    assert result.fee == Decimal("38.43")
    assert result.break_even == 2


def test_document_matches_reproducible_calculation():
    text = Path(economics.ROOT / "docs/ECONOMICS.md").read_text(encoding="utf-8")
    assert economics.render(text) == text
