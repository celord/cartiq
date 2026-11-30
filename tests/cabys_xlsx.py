"""Synthetic CABYS workbooks; tests never download the real 2.8 MB BCCR file.

The builder mimics the published layout (research/cabys-catalog): row 1 empty,
header on row 2, 21 columns, one flattened row per 13-digit leaf code with all
nine ancestor levels repeated, plus unrelated sibling sheets.
"""

import io

from openpyxl import Workbook

LEVEL_LENGTHS = (1, 2, 3, 4, 5, 7, 9, 11, 13)


def build_cabys_xlsx(
    leaves,
    *,
    sheet="Catálogo",
    extra_sheets=("Modificación Cabys", "Cambios"),
):
    """Build a workbook from leaves: (code, description, tax[, ancestors]).

    ``tax`` is the raw cell value (float or text like ``13%``, ``Exento``,
    ``na``). ``ancestors`` optionally gives the eight level descriptions;
    by default they are generated deterministically from the prefix.
    """
    workbook = Workbook()
    catalog = workbook.active
    catalog.title = sheet
    header = []
    for level in range(1, 10):
        header += [f"Categoría {level}", f"Descripción (categoría {level})"]
    header += ["Impuesto", "Nota explicativa 1. Incluye", "Nota explicativa 2. Excluye"]
    for column, title in enumerate(header, start=1):
        catalog.cell(row=2, column=column, value=title)
    for row, leaf in enumerate(leaves, start=3):
        code, description, tax = leaf[0], leaf[1], leaf[2]
        ancestors = leaf[3] if len(leaf) > 3 else None
        for level, length in enumerate(LEVEL_LENGTHS, start=1):
            prefix = code[:length]
            if level == 9:
                text = description
            elif ancestors is not None:
                text = ancestors[level - 1]
            else:
                text = f"Nivel {level} {prefix}"
            catalog.cell(row=row, column=level * 2 - 1, value=prefix)
            catalog.cell(row=row, column=level * 2, value=text)
        catalog.cell(row=row, column=19, value=tax)
    for name in extra_sheets:
        workbook.create_sheet(name).cell(row=1, column=1, value="junk")
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
