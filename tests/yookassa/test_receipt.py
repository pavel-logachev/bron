import pytest

from bron.yookassa.money import format_kopecks, parse_kopecks
from bron.yookassa.receipt import ReceiptItem, build_receipt, normalize_phone, validate_receipt_amount


@pytest.mark.parametrize(("kopecks", "value"), [(0, "0.00"), (5, "0.05"), (105000, "1050.00")])
def test_amount_round_trip(kopecks, value):
    assert format_kopecks(kopecks) == value
    assert parse_kopecks(value) == kopecks


@pytest.mark.parametrize("value", ["-1.00", "1.001", "1e3", "NaN", " 1.00", 1.0, "1,00"])
def test_rejects_invalid_amount(value):
    with pytest.raises(ValueError):
        parse_kopecks(value)


@pytest.mark.parametrize("value", [True, -1, 1.0])
def test_rejects_invalid_kopecks(value):
    with pytest.raises(ValueError):
        format_kopecks(value)


@pytest.mark.parametrize("phone", ["+7 910 005-20-90", "89100052090", "79100052090"])
def test_normalizes_phone(phone):
    assert normalize_phone(phone) == "79100052090"


@pytest.mark.parametrize("mode", ["full_prepayment", "prepayment", "full_payment"])
def test_service_receipt(mode):
    receipt = build_receipt("smoke@example.com", [ReceiptItem("Услуга", 105000, 1)], 1, mode)
    assert receipt == {
        "customer": {"email": "smoke@example.com"},
        "items": [
            {
                "description": "Услуга",
                "amount": {"currency": "RUB", "value": "1050.00"},
                "vat_code": 1,
                "quantity": 1,
                "measure": "piece",
                "payment_subject": "service",
                "payment_mode": mode,
            }
        ],
        "tax_system_code": 1,
        "internet": True,
    }


@pytest.mark.parametrize("contact", ["@example.com", "x@example", "a..b@example.com", "+7 910 spam"])
def test_invalid_contact(contact):
    with pytest.raises(ValueError):
        build_receipt(contact, [ReceiptItem("Услуга", 100, 1)], 1, "prepayment")


def test_validates_total_from_all_items():
    receipt = build_receipt(
        "89100052090", [ReceiptItem("А", 100, 1), ReceiptItem("Б", 50, 2)], 1, "full_payment"
    )
    assert receipt["customer"] == {"phone": "79100052090"}
    validate_receipt_amount(receipt, 150)
    with pytest.raises(ValueError, match="не совпадает"):
        validate_receipt_amount(receipt, 151)


def test_rejects_invalid_receipt_item():
    with pytest.raises(ValueError):
        ReceiptItem("Услуга", 100, 13)
