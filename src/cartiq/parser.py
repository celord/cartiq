from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from xml.etree import ElementTree as ET

from pydantic import BaseModel

from cartiq.timezone import COSTA_RICA

# A Nota de Crédito is stored like an Invoice under this document type (ADR-0003).
CREDIT_NOTE = "NotaCreditoElectronica"
DOCUMENT_TYPES = {
    "FacturaElectronica": "Factura",
    "TiqueteElectronico": "Tiquete",
    CREDIT_NOTE: CREDIT_NOTE,
}
# Hacienda documents that record no purchase.
IGNORED_DOCUMENTS = {"MensajeHacienda"}
# PriceSmart's item number, its Bloomreach pid, is CodigoComercial Tipo 01.
ITEM_NUMBER_CODE_TYPE = "01"


class Line(BaseModel):
    number: int
    cabys: str | None
    code_type: str
    code: str
    description: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    tax_rate: Decimal | None
    tax_amount: Decimal | None
    total: Decimal


class Reference(BaseModel):
    """A Nota de Crédito's InformacionReferencia; only number links (ADR-0003)."""

    number: str
    document_type: str | None
    issued_at: str | None
    code: str | None
    reason: str | None


class Invoice(BaseModel):
    clave: str
    document_type: str
    number: str
    issued_at: datetime
    store_id: str
    store_name: str
    currency: str
    total: Decimal
    lines: list[Line]
    references: list[Reference] = []


@dataclass(frozen=True)
class NotAnInvoice:
    """A Hacienda document that records no purchase (MensajeHacienda)."""

    root: str


def strip_item_prefix(description: str, item_number: str) -> str:
    """Remove PriceSmart's item-number prefix from a line description."""
    prefix = item_number.strip()
    if not prefix or not description.startswith(prefix):
        return description
    remainder = description[len(prefix) :].lstrip(" \t-–—:")
    return remainder or description


def parse_invoice(xml: bytes) -> Invoice | NotAnInvoice:
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as error:
        raise ValueError(f"Malformed XML: {error}") from error
    namespace = root.tag.partition("}")[0] + "}" if root.tag.startswith("{") else ""
    name = root.tag.removeprefix(namespace)
    if name in IGNORED_DOCUMENTS:
        return NotAnInvoice(root=root.tag)
    if name not in DOCUMENT_TYPES:
        raise ValueError(f"Unsupported document: {name}")

    def text(element: ET.Element, path: str) -> str:
        value = element.findtext("/".join(namespace + part for part in path.split("/")))
        if value is None:
            raise ValueError(f"Missing {path}")
        return value

    issued_at = datetime.fromisoformat(text(root, "FechaEmision"))
    if issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=COSTA_RICA)
    else:
        issued_at = issued_at.astimezone(COSTA_RICA)
    lines = []
    for line in root.findall(f"{namespace}DetalleServicio/{namespace}LineaDetalle"):
        tax_rate = line.findtext(f"{namespace}Impuesto/{namespace}Tarifa")
        tax_amount = line.findtext(f"{namespace}Impuesto/{namespace}Monto")
        description = text(line, "Detalle")
        item_number = line.findtext(f"{namespace}UnidadMedidaComercial")
        if item_number is not None:
            description = strip_item_prefix(description, item_number)
        # v4.4 puts the CABYS code in CodigoCABYS, v4.3 in Codigo; invoices
        # from before CABYS existed (2020) carry none.
        cabys = line.findtext(f"{namespace}CodigoCABYS") or line.findtext(
            f"{namespace}Codigo"
        )
        if line.find(f"{namespace}CodigoComercial") is not None:
            code_type = text(line, "CodigoComercial/Tipo")
            code = text(line, "CodigoComercial/Codigo")
        elif item_number is not None:
            code_type, code = ITEM_NUMBER_CODE_TYPE, item_number.strip()
        else:
            raise ValueError("Missing CodigoComercial")
        lines.append(
            Line(
                number=text(line, "NumeroLinea"),
                cabys=cabys,
                code_type=code_type,
                code=code,
                description=description,
                quantity=text(line, "Cantidad"),
                unit=text(line, "UnidadMedida"),
                unit_price=text(line, "PrecioUnitario"),
                tax_rate=tax_rate,
                tax_amount=tax_amount,
                total=text(line, "MontoTotalLinea"),
            )
        )
    # v4.3 names the children TipoDoc/FechaEmision, v4.4 TipoDocIR/FechaEmisionIR;
    # the codes are open enums, kept as text and never validated.
    references = [
        Reference(
            number=text(reference, "Numero").strip(),
            document_type=reference.findtext(f"{namespace}TipoDocIR")
            or reference.findtext(f"{namespace}TipoDoc"),
            issued_at=reference.findtext(f"{namespace}FechaEmisionIR")
            or reference.findtext(f"{namespace}FechaEmision"),
            code=reference.findtext(f"{namespace}Codigo"),
            reason=reference.findtext(f"{namespace}Razon"),
        )
        for reference in root.findall(f"{namespace}InformacionReferencia")
        if (reference.findtext(f"{namespace}Numero") or "").strip()
    ]
    return Invoice(
        clave=text(root, "Clave"),
        document_type=DOCUMENT_TYPES[name],
        number=text(root, "NumeroConsecutivo"),
        issued_at=issued_at,
        store_id=text(root, "Emisor/Identificacion/Numero"),
        store_name=text(root, "Emisor/Nombre"),
        # Optional in v4.3, where an absent currency means colones.
        currency=root.findtext(
            f"{namespace}ResumenFactura/{namespace}CodigoTipoMoneda/{namespace}CodigoMoneda"
        )
        or "CRC",
        total=text(root, "ResumenFactura/TotalComprobante"),
        lines=lines,
        references=references,
    )
