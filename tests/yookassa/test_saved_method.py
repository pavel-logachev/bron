import pytest

from bron.yookassa._decode import payment_data


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ({"payment_method": {"id": "pm-1", "saved": False}}, False),
        ({"payment_method.id": "pm-1", "payment_method.saved": "true"}, True),
        ({"payment_method.id": "pm-1", "payment_method.saved": "false"}, False),
        ({"payment_method_id": "pm-1"}, None),
    ],
)
def test_decodes_saved_payment_method(method, expected):
    payment = payment_data(
        {"id": "pay-1", "status": "succeeded", "amount": {"value": "10.00", "currency": "RUB"}, **method}
    )
    assert payment.payment_method_id == "pm-1"
    assert payment.payment_method_saved is expected
