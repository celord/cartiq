import pytest

from cartiq.catalog import walmart_ean13


@pytest.mark.parametrize(
    ("code", "ean"),
    [
        ("0744100169864", "7441001698644"),
        ("0003700077583", "0037000775836"),
        ("01234567", "0000012345670"),
    ],
)
def test_walmart_commercial_code_to_ean13(code, ean):
    assert walmart_ean13(code) == ean


@pytest.mark.parametrize("code", ["", "0", "0123x", "01234567890123"])
def test_invalid_walmart_commercial_code_is_rejected(code):
    with pytest.raises(ValueError):
        walmart_ean13(code)
