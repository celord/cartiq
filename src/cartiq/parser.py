from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from pydantic import BaseModel

DOCUMENT_TYPES = {"FacturaElectronica": "Factura", "TiqueteElectronico": "Tiquete"}
COSTA_RICA = ZoneInfo("America/Costa_Rica")


class Line(BaseModel):
    number: int
    cabys: str
    code_type: str
    code: str
    description: str
    quantity: Decimal
    unit: str
    unit_price: Decimal
    tax_rate: Decimal | None
    tax_amount: Decimal | None
    total: Decimal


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


@dataclass(frozen=True)
class NotAnInvoice:
    """A Hacienda document that records no purchase (e.g. MensajeHacienda)."""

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
    if name == "MensajeHacienda":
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
        lines.append(
            Line(
                number=text(line, "NumeroLinea"),
                cabys=text(line, "CodigoCABYS"),
                code_type=text(line, "CodigoComercial/Tipo"),
                code=text(line, "CodigoComercial/Codigo"),
                description=description,
                quantity=text(line, "Cantidad"),
                unit=text(line, "UnidadMedida"),
                unit_price=text(line, "PrecioUnitario"),
                tax_rate=tax_rate,
                tax_amount=tax_amount,
                total=text(line, "MontoTotalLinea"),
            )
        )
    return Invoice(
        clave=text(root, "Clave"),
        document_type=DOCUMENT_TYPES[name],
        number=text(root, "NumeroConsecutivo"),
        issued_at=issued_at,
        store_id=text(root, "Emisor/Identificacion/Numero"),
        store_name=text(root, "Emisor/Nombre"),
        currency=text(root, "ResumenFactura/CodigoTipoMoneda/CodigoMoneda"),
        total=text(root, "ResumenFactura/TotalComprobante"),
        lines=lines,
    )
