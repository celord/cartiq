import logging
from decimal import Decimal

import pytest
from cabys_xlsx import build_cabys_xlsx

from cartiq.cabys import (
    CabysNode,
    CabysSourceError,
    diff_cabys,
    normalize_tax,
    parse_cabys_workbook,
)

CAFE_ANCESTORS = (
    "Productos alimenticios, bebidas y tabaco",
    "Productos de molinería",
    "Productos alimenticios, n.c.p.",
    "Café y té",
    "Café descafeinado o tostado",
    "Café tostado",
    "Café tostado, sin descafeinar",
    "Café tostado, sin descafeinar, molido",
)


def test_normalize_tax_covers_the_published_spellings():
    assert normalize_tax(0.13) == Decimal("0.13")
    assert normalize_tax(0.01) == Decimal("0.01")
    assert normalize_tax("0.04") == Decimal("0.04")
    assert normalize_tax("13%") == Decimal("0.13")
    assert normalize_tax("1%") == Decimal("0.01")
    assert normalize_tax("2%") == Decimal("0.02")
    assert normalize_tax("Exento") == Decimal(0)
    assert normalize_tax("exento") == Decimal(0)


def test_normalize_tax_maps_missing_values_to_null():
    assert normalize_tax(None) is None
    assert normalize_tax("") is None
    assert normalize_tax("  ") is None
    assert normalize_tax("na") is None
    assert normalize_tax("NA") is None


def test_normalize_tax_gives_up_on_unknown_text(caplog):
    with caplog.at_level(logging.WARNING):
        assert normalize_tax("por definir") is None
    assert "por definir" in caplog.text


def test_parses_leaf_and_prefix_hierarchy_from_the_second_row():
    data = build_cabys_xlsx(
        [
            (
                "2391102010200",
                "Café tostado, sin descafeinar, molido",
                "1%",
                CAFE_ANCESTORS,
            )
        ]
    )

    assert parse_cabys_workbook(data) == [
        CabysNode("2", "Productos alimenticios, bebidas y tabaco", None, None),
        CabysNode("23", "Productos de molinería", None, "2"),
        CabysNode("239", "Productos alimenticios, n.c.p.", None, "23"),
        CabysNode("2391", "Café y té", None, "239"),
        CabysNode("23911", "Café descafeinado o tostado", None, "2391"),
        CabysNode("2391102", "Café tostado", None, "23911"),
        CabysNode("239110201", "Café tostado, sin descafeinar", None, "2391102"),
        CabysNode(
            "23911020102", "Café tostado, sin descafeinar, molido", None, "239110201"
        ),
        CabysNode(
            "2391102010200",
            "Café tostado, sin descafeinar, molido",
            Decimal("0.01"),
            "23911020102",
        ),
    ]


def test_shared_ancestors_are_parsed_once_with_tax_only_on_leaves():
    data = build_cabys_xlsx(
        [
            ("2391102010200", "Café molido", 0.01),
            ("2391199999900", "Otro café", "Exento"),
        ]
    )

    nodes = parse_cabys_workbook(data)

    codes = [node.code for node in nodes]
    assert len(codes) == len(set(codes)) == 13
    # Parents are ordered before their children so one insert pass satisfies the FK.
    assert codes.index("23911") < codes.index("2391102") < codes.index("2391102010200")
    leaves = {node.code: node.tax for node in nodes if len(node.code) == 13}
    assert leaves == {
        "2391102010200": Decimal("0.01"),
        "2391199999900": Decimal(0),
    }
    assert all(node.tax is None for node in nodes if len(node.code) < 13)


def test_skips_rows_without_a_thirteen_digit_code(caplog):
    data = build_cabys_xlsx(
        [("123", "Código inválido", 0.13), ("2391102010200", "Café", 0.13)]
    )

    with caplog.at_level(logging.WARNING):
        nodes = parse_cabys_workbook(data)

    assert [node.code for node in nodes if len(node.code) == 13] == ["2391102010200"]
    assert "123" in caplog.text


def test_rejects_workbooks_without_the_catalog_sheet():
    data = build_cabys_xlsx([("2391102010200", "Café", 0.13)], sheet="Catalog")

    with pytest.raises(CabysSourceError, match="Catálogo"):
        parse_cabys_workbook(data)


def test_rejects_an_empty_catalog_sheet():
    with pytest.raises(CabysSourceError):
        parse_cabys_workbook(build_cabys_xlsx([]))


def test_rejects_bytes_that_are_not_a_workbook():
    with pytest.raises(CabysSourceError):
        parse_cabys_workbook(b"<html><body>Moved</body></html>")


def test_diff_reports_added_changed_retired_and_revived_codes():
    nodes = [
        CabysNode("2", "Alimentos", None, None),
        CabysNode("21", "Alimentos viejos", None, "2"),
        CabysNode("23", "Retirado antes", None, "2"),
        CabysNode("3", "Bebidas", None, None),
    ]
    existing = {
        "2": ("Alimentos", None, False),
        "21": ("Alimentos frescos", None, False),
        "22": ("Eliminado", None, False),
        "23": ("Retirado antes", None, True),
        "24": ("Retirado hace tiempo", None, True),
    }

    diff = diff_cabys(existing, nodes)

    assert diff.added == ["3"]
    assert diff.changed == ["21", "23"]
    # 24 was retired already: only newly missing codes are reported.
    assert diff.retired == ["22"]


def test_diff_of_a_first_load_adds_everything():
    nodes = parse_cabys_workbook(build_cabys_xlsx([("2391102010200", "Café", "1%")]))

    diff = diff_cabys({}, nodes)

    assert diff.added == sorted(node.code for node in nodes)
    assert diff.changed == []
    assert diff.retired == []
