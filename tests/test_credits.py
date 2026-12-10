from decimal import Decimal as D

from cartiq.credits import (
    AMBIGUOUS,
    CURRENCY_MISMATCH,
    UNLINKED,
    Document,
    DocumentLine,
    LineCredit,
    allocate,
)


def line(number, total, cabys="111", code="A", description="ITEM"):
    return DocumentLine(number, cabys, code, description, D(total))


def invoice(*lines, clave="INV", number="0001", currency="CRC", total=None):
    total = D(total) if total is not None else sum((l.total for l in lines), D(0))
    return Document(clave, number, currency, total, tuple(lines))


def note(*lines, clave="NC1", references=("INV",), currency="CRC"):
    total = sum((l.total for l in lines), D(0))
    return Document(clave, clave, currency, total, tuple(lines), tuple(references))


def test_partial_credit_reduces_the_matching_line():
    result = allocate(
        [note(line(1, "40", code="B"))],
        [invoice(line(1, "100"), line(2, "100", code="B"))],
    )
    assert result.credits == [LineCredit("NC1", 1, "INV", 2, D(40))]
    assert result.held == {} and result.excess == {}


def test_duplicate_lines_fill_in_line_order_up_to_each_line_total():
    result = allocate([note(line(1, "150"))], [invoice(line(1, "100"), line(2, "100"))])
    assert result.credits == [
        LineCredit("NC1", 1, "INV", 1, D(100)),
        LineCredit("NC1", 1, "INV", 2, D(50)),
    ]


def test_item_number_in_the_description_matches_when_codes_differ():
    credit = line(1, "10", code="X", description="777888 IMPRESORA")
    result = allocate([note(credit)], [invoice(line(1, "10", code="777888"))])
    assert result.credits == [LineCredit("NC1", 1, "INV", 1, D(10))]


def test_different_cabys_never_matches_and_the_remainder_is_unallocated():
    result = allocate([note(line(1, "30", cabys="999"))], [invoice(line(1, "100"))])
    assert result.credits == [LineCredit("NC1", 1, "INV", None, D(30))]


def test_line_cap_overflows_into_unallocated_and_invoice_cap_into_excess():
    first = note(line(1, "80"), clave="NC1")
    second = note(line(1, "50"), clave="NC2")
    result = allocate(
        [first, second], [invoice(line(1, "60"), line(2, "40", code="Z"))]
    )
    assert result.credits == [
        LineCredit("NC1", 1, "INV", 1, D(60)),
        LineCredit("NC1", 1, "INV", None, D(20)),
        LineCredit("NC2", 1, "INV", None, D(20)),
    ]
    assert result.excess == {"NC2": D(30)}


def test_links_by_consecutivo_when_numero_is_not_a_clave():
    result = allocate(
        [note(line(1, "5"), references=("0001",))], [invoice(line(1, "10"))]
    )
    assert result.links == {("NC1", "0001"): "INV"}
    assert result.credits == [LineCredit("NC1", 1, "INV", 1, D(5))]


def test_unlinked_and_currency_mismatch_are_held_without_allocations():
    result = allocate(
        [
            note(line(1, "5"), clave="NC1", references=("MISSING",)),
            note(line(1, "5"), clave="NC2", currency="USD"),
        ],
        [invoice(line(1, "10"))],
    )
    assert result.credits == []
    assert result.held == {"NC1": UNLINKED, "NC2": CURRENCY_MISMATCH}


def test_one_note_can_credit_several_invoices():
    result = allocate(
        [note(line(1, "5"), line(2, "7", code="B"), references=("I1", "I2"))],
        [
            invoice(line(1, "10"), clave="I1", number="1"),
            invoice(line(1, "10", code="B"), clave="I2", number="2"),
        ],
    )
    assert result.credits == [
        LineCredit("NC1", 1, "I1", 1, D(5)),
        LineCredit("NC1", 2, "I2", 1, D(7)),
    ]


def test_consecutivo_links_only_within_the_credit_notes_store():
    other = Document("OTHER", "0001", "CRC", D(10), (line(1, "10"),), (), "S2")
    mine = Document("MINE", "0001", "CRC", D(10), (line(1, "10"),), (), "S1")
    credit = Document("NC1", "NC1", "CRC", D(5), (line(1, "5"),), ("0001",), "S1")
    result = allocate([credit], [mine, other])
    assert result.links == {("NC1", "0001"): "MINE"}
    assert result.credits == [LineCredit("NC1", 1, "MINE", 1, D(5))]


def test_several_same_store_consecutivo_matches_hold_the_note_as_ambiguous():
    first = Document("A", "0001", "CRC", D(10), (line(1, "10"),), (), "S1")
    second = Document("B", "0001", "CRC", D(10), (line(1, "10"),), (), "S1")
    credit = Document("NC1", "NC1", "CRC", D(5), (line(1, "5"),), ("0001",), "S1")
    result = allocate([credit], [first, second])
    assert result.credits == []
    assert result.held == {"NC1": AMBIGUOUS}
    # A Clave still links regardless of consecutivo collisions.
    by_clave = Document("NC2", "NC2", "CRC", D(5), (line(1, "5"),), ("B",), "S1")
    assert allocate([by_clave], [first, second]).links == {("NC2", "B"): "B"}
