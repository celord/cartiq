"""Credit allocation: Notas de Crédito reduce the Invoice Lines they credit (ADR-0003).

``allocate`` is pure; ``recompute`` reloads an owner's documents, allocates
every credit note again and replaces the stored allocations. ingest() calls it
on every run, so a credit note or a referenced invoice arriving in any order,
or being re-ingested, ends in the same allocations.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal

from psycopg import Connection

from cartiq.parser import CREDIT_NOTE

# True unless the row belongs to a Nota de Crédito. Needs alias i (invoice);
# every read that sums Invoice Lines, and every matcher, applies it.
NOT_CREDIT_NOTE = f"i.document_type <> '{CREDIT_NOTE}'"
# Credit allocated to an Invoice Line; needs aliases i and l.
CREDITED = """(SELECT COALESCE(sum(lc.amount), 0) FROM line_credit lc
    WHERE lc.invoice_clave = i.clave AND lc.invoice_line = l.line_number)"""

UNLINKED = "factura referenciada no ingerida"
CURRENCY_MISMATCH = "moneda distinta a la factura referenciada"
AMBIGUOUS = "ambiguous"

_ITEM_NUMBER = re.compile(r"^(\d+)[\s\-–—:]")


@dataclass(frozen=True)
class DocumentLine:
    number: int
    cabys: str | None
    code: str
    description: str
    total: Decimal


@dataclass(frozen=True)
class Document:
    """An Invoice or a Nota de Crédito; only credit notes carry references."""

    clave: str
    number: str
    currency: str
    total: Decimal
    lines: tuple[DocumentLine, ...]
    references: tuple[str, ...] = ()
    # The issuing Store: a consecutivo is unique only within one issuer.
    store: str = ""


@dataclass(frozen=True)
class LineCredit:
    credit_clave: str
    credit_line: int
    invoice_clave: str
    # None marks an Unallocated credit: it reduces the invoice, not a line.
    invoice_line: int | None
    amount: Decimal


@dataclass
class Allocation:
    credits: list[LineCredit] = field(default_factory=list)
    # (credit clave, reference Numero) -> the linked invoice's clave.
    links: dict[tuple[str, str], str] = field(default_factory=dict)
    held: dict[str, str] = field(default_factory=dict)
    excess: dict[str, Decimal] = field(default_factory=dict)


def _item_number(description: str) -> str | None:
    found = _ITEM_NUMBER.match(description)
    return found.group(1) if found else None


def lines_match(credit: DocumentLine, invoice: DocumentLine) -> bool:
    """Same CABYS plus the commercial code or the description's item number."""
    if credit.cabys != invoice.cabys:
        return False
    return (
        credit.code == invoice.code
        or _item_number(credit.description) == invoice.code
        or _item_number(invoice.description) == credit.code
    )


def allocate(notes: list[Document], invoices: list[Document]) -> Allocation:
    """Allocate credit notes, in the given order, to the invoices they reference.

    Credits fill matching lines in line order up to each line's total; the
    remainder is an Unallocated credit capped at the invoice total across all
    credit notes; anything beyond is excess. Nothing here changes on Ignored
    lines: reads decide whether a credit counts.
    """
    by_clave = {invoice.clave: invoice for invoice in invoices}
    by_number: dict[tuple[str, str], list[Document]] = {}
    for invoice in invoices:
        by_number.setdefault((invoice.store, invoice.number), []).append(invoice)
    line_room = {
        (invoice.clave, line.number): line.total
        for invoice in invoices
        for line in invoice.lines
    }
    invoice_room = {invoice.clave: invoice.total for invoice in invoices}
    result = Allocation()
    for note in notes:
        linked = []
        ambiguous = False
        for number in note.references:
            invoice = by_clave.get(number)
            if invoice is None:
                # A consecutivo links only to the credit note's own Store.
                matches = by_number.get((note.store, number), [])
                if len(matches) > 1:
                    ambiguous = True
                    continue
                invoice = matches[0] if matches else None
            if invoice is None or invoice.clave == note.clave:
                continue
            result.links[(note.clave, number)] = invoice.clave
            if invoice.currency == note.currency and invoice not in linked:
                linked.append(invoice)
        if not linked:
            if any(key[0] == note.clave for key in result.links):
                result.held[note.clave] = CURRENCY_MISMATCH
            else:
                result.held[note.clave] = AMBIGUOUS if ambiguous else UNLINKED
            continue
        excess = Decimal(0)
        for line in note.lines:
            remaining = line.total
            for invoice in linked:
                for target in invoice.lines:
                    if remaining <= 0:
                        break
                    if not lines_match(line, target):
                        continue
                    key = (invoice.clave, target.number)
                    amount = min(remaining, line_room[key], invoice_room[invoice.clave])
                    if amount <= 0:
                        continue
                    result.credits.append(
                        LineCredit(
                            note.clave,
                            line.number,
                            invoice.clave,
                            target.number,
                            amount,
                        )
                    )
                    line_room[key] -= amount
                    invoice_room[invoice.clave] -= amount
                    remaining -= amount
            for invoice in linked:
                amount = min(remaining, invoice_room[invoice.clave])
                if amount <= 0:
                    continue
                result.credits.append(
                    LineCredit(note.clave, line.number, invoice.clave, None, amount)
                )
                invoice_room[invoice.clave] -= amount
                remaining -= amount
            excess += remaining
        if excess > 0:
            result.excess[note.clave] = excess
    return result


def _documents(conn: Connection, owner: str, credit_notes: bool) -> list[Document]:
    rows = conn.execute(
        f"""SELECT i.clave, i.numero_consecutivo, i.currency, i.total, i.store_id,
                   l.line_number, l.cabys_code, l.commercial_code, l.description,
                   l.line_total,
                   ARRAY(SELECT r.numero FROM credit_reference r
                         WHERE r.credit_clave = i.clave ORDER BY r.position)
            FROM invoice i LEFT JOIN invoice_line l ON l.invoice_id = i.id
            WHERE i.owner = %s AND ({NOT_CREDIT_NOTE}) <> %s
            ORDER BY i.issued_at, i.clave, l.line_number""",
        (owner, credit_notes),
    ).fetchall()
    documents: dict[str, Document] = {}
    for clave, number, currency, total, store, *line, references in rows:
        document = documents.setdefault(
            clave,
            Document(clave, number, currency, total, (), tuple(references), store),
        )
        if line[0] is not None:
            documents[clave] = Document(
                clave,
                number,
                currency,
                total,
                (*document.lines, DocumentLine(*line)),
                document.references,
                store,
            )
    return list(documents.values())


def recompute(conn: Connection, owner: str) -> Allocation:
    """Replace the owner's stored allocations with a fresh ``allocate`` run."""
    notes = _documents(conn, owner, credit_notes=True)
    result = allocate(notes, _documents(conn, owner, credit_notes=False))
    claves = [note.clave for note in notes]
    conn.execute("DELETE FROM line_credit WHERE credit_clave = ANY(%s)", (claves,))
    conn.execute("DELETE FROM credit_note WHERE clave = ANY(%s)", (claves,))
    conn.execute(
        "UPDATE credit_reference SET invoice_clave = NULL WHERE credit_clave = ANY(%s)",
        (claves,),
    )
    for (credit_clave, number), invoice_clave in result.links.items():
        conn.execute(
            """UPDATE credit_reference SET invoice_clave = %s
               WHERE credit_clave = %s AND numero = %s""",
            (invoice_clave, credit_clave, number),
        )
    for note in notes:
        conn.execute(
            "INSERT INTO credit_note (clave, held_reason, excess) VALUES (%s, %s, %s)",
            (
                note.clave,
                result.held.get(note.clave),
                result.excess.get(note.clave, Decimal(0)),
            ),
        )
    for credit in result.credits:
        conn.execute(
            """INSERT INTO line_credit (credit_clave, credit_line, invoice_clave,
                   invoice_line, amount) VALUES (%s, %s, %s, %s, %s)""",
            (
                credit.credit_clave,
                credit.credit_line,
                credit.invoice_clave,
                credit.invoice_line,
                credit.amount,
            ),
        )
    return result
