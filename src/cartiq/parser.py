from datetime import datetime
from decimal import Decimal
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

from pydantic import BaseModel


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
    number: str
    issued_at: datetime
    store_id: str
    store_name: str
    currency: str
    total: Decimal
    lines: list[Line]


def parse_invoice(xml: bytes) -> Invoice:
    root = ET.fromstring(xml)
    namespace = root.tag.partition("}")[0] + "}" if root.tag.startswith("{") else ""
    if root.tag != namespace + "FacturaElectronica":
        raise ValueError("Only FacturaElectronica is supported")

    def text(element: ET.Element, path: str) -> str:
        value = element.findtext("/".join(namespace + part for part in path.split("/")))
        if value is None:
            raise ValueError(f"Missing {path}")
        return value

    issued_at = datetime.fromisoformat(text(root, "FechaEmision"))
    costa_rica = ZoneInfo("America/Costa_Rica")
    if issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=costa_rica)
    else:
        issued_at = issued_at.astimezone(costa_rica)
    lines = []
    for line in root.findall(f"{namespace}DetalleServicio/{namespace}LineaDetalle"):
        tax_rate = line.findtext(f"{namespace}Impuesto/{namespace}Tarifa")
        tax_amount = line.findtext(f"{namespace}Impuesto/{namespace}Monto")
        lines.append(
            Line(
                number=text(line, "NumeroLinea"),
                cabys=text(line, "CodigoCABYS"),
                code_type=text(line, "CodigoComercial/Tipo"),
                code=text(line, "CodigoComercial/Codigo"),
                description=text(line, "Detalle"),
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
        number=text(root, "NumeroConsecutivo"),
        issued_at=issued_at,
        store_id=text(root, "Emisor/Identificacion/Numero"),
        store_name=text(root, "Emisor/Nombre"),
        currency=text(root, "ResumenFactura/CodigoTipoMoneda/CodigoMoneda"),
        total=text(root, "ResumenFactura/TotalComprobante"),
        lines=lines,
    )
