from cartiq.parser import strip_item_prefix


def test_strips_an_item_number_prefix_separated_by_a_space():
    assert strip_item_prefix("123456 ARROZ JAZMIN", "123456") == "ARROZ JAZMIN"


def test_strips_an_item_number_prefix_separated_by_a_hyphen():
    assert strip_item_prefix("654321-ATUN EN AGUA", "654321") == "ATUN EN AGUA"


def test_keeps_a_description_that_does_not_start_with_the_item_number():
    assert strip_item_prefix("ARROZ JAZMIN", "123456") == "ARROZ JAZMIN"


def test_keeps_a_description_that_is_only_the_item_number():
    assert strip_item_prefix("123456", "123456") == "123456"


def _fixture(name):
    from pathlib import Path

    return (Path(__file__).parent / "fixtures" / name).read_bytes()


def test_parses_a_v43_nota_de_credito_and_its_reference():
    from decimal import Decimal

    from cartiq.parser import CREDIT_NOTE, Reference, parse_invoice

    note = parse_invoice(_fixture("pricesmart-nota-credito-v43.xml"))
    assert note.document_type == CREDIT_NOTE
    assert note.total == Decimal("4545.00000")
    assert [(l.cabys, l.code, l.description) for l in note.lines] == [
        ("1234567890123", "123456", "ARROZ JAZMIN FICTICIO")
    ]
    assert note.references == [
        Reference(
            number="00000000000000000000000000000000000000000000000003",
            document_type="01",
            issued_at="2025-11-20T00:00:00",
            code="01",
            reason="Devolución ficticia de un arroz",
        )
    ]


def test_parses_v44_reference_names():
    from cartiq.parser import parse_invoice

    note = parse_invoice(_fixture("walmart-nota-credito-v44.xml"))
    [reference] = note.references
    assert (reference.number, reference.document_type, reference.issued_at) == (
        "00100001010000000001",
        "01",
        "2025-11-16T10:15:30-06:00",
    )
    assert reference.code == "06"


def test_unknown_reference_codes_never_fail_and_invoices_have_no_references():
    from cartiq.parser import parse_invoice

    xml = (
        _fixture("walmart-nota-credito-v44.xml")
        .replace(b"<Codigo>06</Codigo>", b"<Codigo>17</Codigo>")
        .replace(b"<TipoDocIR>01</TipoDocIR>", b"<TipoDocIR>42</TipoDocIR>")
    )
    assert parse_invoice(xml).references[0].code == "17"
    assert parse_invoice(_fixture("walmart-factura.xml")).references == []
