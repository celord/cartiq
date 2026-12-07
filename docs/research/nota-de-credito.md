# What does a Nota de Crédito look like as a Hacienda electronic document, and how does cartiq link it to the Invoice it adjusts?

Research for issue #37 (map #35). Checked 2026-12-06. Primary sources: the official v4.4 `NotaCreditoElectronica` XSD (fetched via the apis.gometa.org mirror of Hacienda's schema CDN), real PriceSmart credit-note XML received in this mailbox (kept as local artifacts under `samples/failed/`, which is gitignored), and Hacienda's published NC/ND guides and FAQ. Direct fetches from `hacienda.go.cr` and `cdn.comprobanteselectronicos.go.cr` are bot-blocked from this machine (HTTP 400/403), so annex/resolution content was verified through search-indexed text of the official PDFs; every such claim cites the official URL and is marked as index-verified. The v4.3 XSD could not be fetched (mirror 404); the v4.3 shape is instead proven by real signed v4.3 documents (below).

## Short answer

- A `NotaCreditoElectronica` is a standalone signed XML comprobante that **reuses the Factura's `DetalleServicio/LineaDetalle` and `ResumenFactura` element names**, so the Phase 1 parser's existing field reads apply almost unchanged. Amounts are always **positive**; the reduction of spending happens when the consumer applies the NC, not in the XML.
- Linkage to the original document lives in **`InformacionReferencia`, which is required on every NC** (XSD: `minOccurs` defaults to 1, `maxOccurs="10"` — one NC may reference up to 10 documents). The key field is `Numero`: in real senders it carries the **50-digit Clave of the referenced invoice** (Walmart's validator also accepts the 20-digit consecutivo). Link an NC to an Invoice by matching `InformacionReferencia/Numero` against `Invoice.clave` (and secondarily `Invoice.number`).
- **The reference element names changed between schema versions**: v4.3 uses `TipoDoc` / `FechaEmision` inside `InformacionReferencia`; v4.4 renamed them `TipoDocIR` / `FechaEmisionIR`. The parser must accept both (real PriceSmart NCs in the wild are v4.3; new documents are v4.4, mandatory since 2025-09-01).
- Both stores deliver credit notes to consumers as **XML attachments in the same email channel as invoices**, so Phase 1 ingestion already fetches them; the parser currently drops them via `IGNORED_DOCUMENTS`. PriceSmart's is proven by real artifacts in this repo's mailbox; Walmart's customer-side NC email delivery is not publicly documented (gap), though Walmart's supplier-side e-invoicing pipeline (Gosocket) strictly requires the reference.
- Partial adjustments are legal (cumulative NC amounts may not exceed the referenced comprobante's amount plus debit notes), and an NC need not carry a semantically accurate `Codigo` — real PriceSmart NCs used `Codigo=01` ("Anula") for what the `Razon` describes as a devolución. Treat `Codigo`/`Razon` as informational; link on `Numero` and reduce by amounts.

## Sources

| Source | Owner | Form |
|---|---|---|
| v4.4 NC schema: `https://apis.gometa.org/4.4/hacienda/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/NotaCreditoElectronica_V4.4.xsd` (mirror of `https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/notaCreditoElectronica`) | Hacienda (mirrored) | XSD, 121,919 bytes, downloaded and analyzed |
| `https://www.hacienda.go.cr/docs/ANEXOS_Y_ESTRUCTURAS_V4.4.pdf` | Hacienda (DGT) | PDF, index-verified (direct fetch blocked) |
| `https://www.hacienda.go.cr/docs/Resolucion_Comprobantes_Electronicos_DGT-R-48-2016_v4.1.pdf` | Hacienda (DGT) | PDF, index-verified (Art. 4 consecutivo, Art. 5 clave) |
| `https://www.hacienda.go.cr/docs/QuedebotenerpresenteparaemitiryentregarunCE.pdf` | Hacienda (DGT) | FAQ PDF, index-verified |
| `https://www.hacienda.go.cr/docs/ComprobantesElectronicos-GeneralidadesyVersion4.4.marzo2025.pdf` | Hacienda (DGT) | Slide deck, index-verified |
| `https://www.hacienda.go.cr/docs/GuiaparaGenerarNotasdeCreditoyDebito.pdf` | Hacienda (DGT) | FCE NC/ND guide, index-verified |
| Real v4.3 PriceSmart NCs: `samples/failed/NotaCreditoElectronica__18898a25f8eb2c4d.xml`, `samples/failed/NotaCreditoElectronica__18bdafd71f76e9dd.xml` | PriceSmart via Hacienda CA | XML received in this mailbox (gitignored local artifacts) |
| Synthetic fixture: `tests/fixtures/pricesmart-nota-credito.xml` | cartiq | Test fixture (used by `tests/test_ingestion.py:249`) |
| `https://gss-latam-sp.custhelp.com/ci/fattach/get/8265476/0/filename/Walmart+EBS+LA+CR+-+Instructivo+de+funcionalidad+GoSocket.pdf` | Walmart / Gosocket | Supplier e-invoicing instructivo |
| `https://www.walmartcentroamerica.com/noticias/2025/08/solo-clientes-inscritos-en-la-direccion-general-de-tributacion-p` | Walmart CR | News, 2025-08 |
| `https://www.walmart.co.cr/preguntas-frecuentes`, `https://www.walmart.co.cr/terminos-y-condiciones-cancelaciones-y-devoluciones` | Walmart CR | Storefront policy pages |
| `https://www.pricesmart.com/es-cr/terminos-y-condiciones`, `https://www.pricesmart.com/es-cr/politicas-locales` | PriceSmart CR | Storefront policy pages |
| `https://ticuenta.com/blog/factura-electronica-4-4-costa-rica`, `https://aster.astranexo.com/docs/conceptos/clave/`, `https://box4.dev/es/costa-rica/generador-clave-factura` | Vendors | Secondary confirmations of clave anatomy |
| `https://facbox.com/blog/hacienda-4-4-v2-cambios-obligatorios-noviembre-2026` | FACBOX (vendor) | Secondary: upcoming v4.4 reference-code additions |

## 1. The v4 XML shape of a Nota de Crédito

From the official v4.4 XSD (root sequence, in order):

1. `Clave` — 50 digits (`\d{50}`), the comprobante's identity and QR key.
2. `ProveedorSistemas` (≤20 chars), `CodigoActividadEmisor?`, `CodigoActividadReceptor?`.
3. `NumeroConsecutivo` — 20 digits (`\d{20}`).
4. `FechaEmision` (dateTime), `Emisor` (required), `Receptor?` (optional in the schema; present in both real PriceSmart NCs).
5. `CondicionVenta`, `CondicionVentaOtros?`, `PlazoCredito?`.
6. `DetalleServicio?` → `LineaDetalle` (max 1000): same child names as Factura — `NumeroLinea`, `CodigoCABYS?` (v4.4) / `Codigo?` (v4.3), `CodigoComercial?`, `Cantidad`, `UnidadMedida`, `Detalle`, `PrecioUnitario`, `MontoTotal`, `SubTotal`, `Impuesto` blocks, `MontoTotalLinea`.
7. `ResumenFactura` — same name as in Factura: `CodigoTipoMoneda`, `TotalVenta` + `TotalVentaNeta` (required), `TotalGravado/Exento/NoSujeto?`, `TotalImpuesto?`, `TotalComprobante` (required; = venta neta + impuestos + otros cargos − IVA devuelto).
8. `InformacionReferencia` — **required, 1..10 occurrences** (the linkage; section 2).
9. `Otros?` (free extension segment — Walmart puts claim data here), `ds:Signature` (XAdES, signed by the emitter with a Hacienda CA certificate).

Amount fields (`DecimalDineroType`: 18 total digits, 5 fraction digits, range 0–9999999999999.99999) are **unsigned**: both real NCs carry positive `MontoTotalLinea`, `TotalVenta`, `TotalComprobante` (e.g. ₡119,995.00 including ₡13,804.73 IVA). There is **no `Monto` element inside `InformacionReferencia`** — the adjusted amounts live only in the line items and totals, exactly like a Factura.

Version status: v4.4 is mandatory for new documents since 2025-09-01; older versions (v4.3 and below) remain valid only for NC/ND adjusting documents issued while their version was in force (ANEXOS_Y_ESTRUCTURAS_V4.4.pdf, index-verified). Real PriceSmart NCs from 2023 are v4.3 — cartiq will see both namespaces (`.../v4.3/notaCreditoElectronica` and `.../v4.4/notaCreditoElectronica`); the parser already derives the namespace from the root tag, so it is version-agnostic.

### Clave anatomy (how to recognize document types inside a Clave)

Per DGT-R-48-2016 Art. 5 (index-verified) and confirmed by vendor docs: positions 1–3 country (`506`), 4–9 issue date `DDMMYY`, 10–21 emitter ID (12 digits: cédula física + `000`, jurídica + `00`), 22–41 consecutivo (branch 3 + terminal 5 + **document type 2** + sequential 10), 42 situation (`1` normal), 43–50 security code. Document-type codes in the consecutivo: `01` Factura, `02` Nota de Débito, `03` **Nota de Crédito**, `04` Tiquete. Real example: NC clave `50607062300310123170700600061030000059957177521152` = `506|070623|003101231707|006|00061|03|0000059957|1|77521152` — PriceSmart (3101231707), branch 006, terminal 00061, type 03. This gives a cheap sanity check: an NC's own Clave always has `03` at positions 30–31, and the referenced invoice's Clave has `01` (Factura) or `04` (Tiquete).

## 2. Linkage: `InformacionReferencia`

Schema (v4.4 XSD, lines 880+): required element, `maxOccurs="10"`. Children:

| v4.4 element | v4.3 name | Req. | Meaning |
|---|---|---|---|
| `TipoDocIR` | `TipoDoc` | yes | Type of referenced document: `01` Factura, `02` ND, `03` NC, `04` Tiquete, `05` Nota despacho, `06` Contrato, `07` Procedimiento, `08` Contingencia, `09` Devolución mercadería, `10` Rechazado por MH, `11` Sustituye factura rechazada, `12` Sust. exportación, `13` Mes vencido, `14` Régimen Especial, `15` Sust. FE Compra, `16` Proveedor No Domiciliado, `17` NC a FE Compra, `18` ND a FE Compra, `99` Otros |
| `TipoDocRefOTRO?` | — | if `99` | Free description of the document type |
| `Numero?` | `Numero` | no* | **Clave (50) or consecutivo (20) of the referenced document**; typed as a ≤50-char string in the XSD, but the v4.4 annex requires a valid Clave when the referenced document is an electronic comprobante (index-verified) |
| `FechaEmisionIR` | `FechaEmision` | yes | Issue date of the referenced document |
| `Codigo?` | `Codigo` | no | Reference code: `01` Anula, `02` Corrige texto, `04` Referencia a otro documento, `05` Sustituye provisional, `06` Devolución mercancía, `07` Sustituye comprobante, `08` Factura endosada, `09` NC financiera, `10` ND financiera, `11` Prov. No Domiciliado, `12` Crédito exoneración, `99` Otros |
| `CodigoReferenciaOTRO?` | — | if `99` | Free description |
| `Razon?` | `Razon` | no | Free text, ≤180 chars |

\* Optional in the schema but mandatory in practice: Hacienda's v4.4 deck states the Información de Referencia section "se vuelve estrictamente obligatorio en este comprobante" with "Clave Numérica obligatoria en caso de hacer referencia a un CE" (index-verified), and the v4.4 annex validates that cumulative adjustments do not exceed the referenced comprobante's amount (plus NDs) — which requires the reference. Both real PriceSmart NCs carry exactly one reference.

**Real evidence** (both documents signed by PriceSmart under Hacienda CA "CA PERSONA JURIDICA", XAdES policy = DGT-R-48-2016 v4.3):

```xml
<InformacionReferencia>
  <TipoDoc>01</TipoDoc>
  <Numero>50604062300310123170700600013010000053049177771093</Numero>
  <FechaEmision>2023-06-04T00:00:00</FechaEmision>
  <Codigo>01</Codigo>
  <Razon>Devolución por defecto de fábrica y está en garantía</Razon>
</InformacionReferencia>
```

The referenced `Numero` is the **full 50-digit Clave of the original Factura** (positions 30–31 = `01`), not the 20-digit consecutivo. The second real NC follows the same pattern (`Razon`: "Productos perecederos en mal estado").

Caveats for linkage design:

- **`Codigo` is not trustworthy semantically.** Both real NCs are devoluciones/warranty returns but used `Codigo=01` ("Anula documento"), not `06` ("Devolución de mercancía"). Link on `Numero`; use `Codigo`/`Razon` for display only.
- **Partial adjustments are allowed** — an NC may credit fewer lines or a smaller amount than the invoice (annex rule: the sum of NCs referencing a comprobante cannot exceed that comprobante's amount plus its debit notes; index-verified). Do not assume one NC zeroes one invoice.
- **Multi-reference is allowed** (up to 10), and the reverse also holds: one invoice can accumulate several NCs. The data model must be NC→invoices (many-to-many in principle), not 1:1.
- A vendor blog reports Hacienda will add reference codes 13–17 (anulación/corrección por error material, sustitución, pago a comprobante) effective November 2026 (FACBOX, secondary, not yet in the mirrored XSD snapshot). Treat `Codigo`/`TipoDocIR` as open enums: never hard-fail on an unknown value.
- Rejected facturas never get NCs: "Si una Factura o un Tiquete Electrónico es rechazado por el MH, no es necesario emitir una NC... lo que corresponde es emitir una nueva factura" (Hacienda FAQ, index-verified). Only state "Aceptado" (code 1) documents have tax validity — an NC referencing a rejected invoice should not occur.

## 3. How Walmart CR and PriceSmart CR deliver credit notes by email

### PriceSmart (proven by real artifacts)

PriceSmart emails the NC **XML as an attachment directly to the customer's Gmail** — both real NCs in `samples/failed/` were received this way, with `Receptor/CorreoElectronico` set to the account holder's address and `Receptor/Identificacion` the customer's cédula. Sender identity matches the facturas: `Emisor` = Prismar de Costa Rica S.A. (`3101231707`), `NombreComercial` = PriceSmart, `CorreoElectronico` = `facturaelectronica@pricesmart.com`. Because cartiq's ingestion keys on per-Store Gmail labels (`store_labels` in `src/cartiq/gmail.py`) and takes the first XML attachment, **NC messages under the PriceSmart store label are already fetched and parsed — the parser just drops them** (`IGNORED_DOCUMENTS` → `NotAnInvoice`, handled at `src/cartiq/pipeline.py:114`).

Public policy context (no NC-delivery documentation exists): returns require the original factura/tiquete; refunds go back to the original payment method (~5 business days for non-defective returns; warranty path is repair → substitution → refund of price paid) (`https://www.pricesmart.com/es-cr/terminos-y-condiciones`, `https://www.pricesmart.com/es-cr/politicas-locales`). The NC email is the tax-document side of that refund; PriceSmart publishes nothing about it (gap — the repo artifacts are the evidence).

### Walmart (supplier side proven; customer side partially documented)

Supplier side (Gosocket instructivo): Walmart CR's e-invoicing platform **requires `InformacionReferencia` to carry the referenced document's number — 20-digit consecutivo or 50-digit Clave — and auto-rejects supplier NCs that omit it**; claim-related data (WMNumeroVendedor, WMEnviarGLN, WMNumeroReclamo, WMFechaReclamo) goes in the `Otros` segment; NC classes include NCCLAIM, NCProntoPago, NCOtros, NCGastos. This is strong external confirmation that the Clave/consecutivo in `InformacionReferencia/Numero` is the industry-standard linkage key.

Customer side: since 2025-08-23 only clients registered with the DGT (with cédula/jurídica) receive electronic facturas from Walmart/Masxmenos/Maxi Palí/Palí; online checkout can email the factura (`https://www.walmartcentroamerica.com/noticias/2025/08/solo-clientes-inscritos-en-la-direccion-general-de-tributacion-p`). In-store returns are handled with the factura/tiquete and refunded via the original payment method (`https://www.walmart.co.cr/preguntas-frecuentes`, `.../terminos-y-condiciones-cancelaciones-y-devoluciones`). **No public source documents Walmart emailing NC XML to customers** (gap); no Walmart NC sample exists in the repo mailbox artifacts either. Expect the same shape when it happens: same store label, XML attachment, `InformacionReferencia` present (Walmart's own pipeline enforces it).

## 4. What the Phase 1 parser must special-case

`src/cartiq/parser.py` currently maps only `FacturaElectronica`/`TiqueteElectronica` and returns `NotAnInvoice` for `NotaCreditoElectronica` (`IGNORED_DOCUMENTS`, line 12). For Phase 3 ("Credit notes reduce spending totals", `docs/roadmap.md`):

1. **Almost all field reads transfer unchanged.** NC uses the same `Clave`, `NumeroConsecutivo`, `FechaEmision`, `Emisor/Identificacion/Numero` (store id), `Emisor/Nombre`, `DetalleServicio/LineaDetalle` (with the same v4.3 `Codigo` vs v4.4 `CodigoCABYS` fallback already handled at lines 90–94), and `ResumenFactura/TotalComprobante`. The existing namespace derivation makes it version-agnostic.
2. **New extraction: `InformacionReferencia` (loop, up to 10).** Accept both child-name sets: v4.3 `TipoDoc`/`FechaEmision` and v4.4 `TipoDocIR`/`FechaEmisionIR` (real documents prove both occur). Link key: `Numero` matched against `Invoice.clave`; also try `Invoice.number` (20-digit consecutivo) since Walmart accepts consecutivos.
3. **Amounts are positive — subtract at apply time.** Reduce spending by the NC's `TotalComprobante` (or per-line `MontoTotalLinea` for line-level accuracy); never expect negative values in the XML. Decide gross vs. net: `TotalComprobante` includes IVA, matching how Factura totals are stored today.
4. **Cardinality is many-to-many.** One NC → up to 10 invoices; one invoice → multiple partial NCs. Keep references as a list, not a single column.
5. **Don't trust `Codigo`/`Razon` semantics** (real `Codigo=01` on devoluciones) and don't hard-fail unknown enum values (November 2026 code additions pending).
6. **Fixture gap:** `tests/fixtures/pricesmart-nota-credito.xml` is synthetic — all-zero Clave, no `Receptor`, and **no `InformacionReferencia`**, which a real NC can never lack. Phase 3 tests should use a sanitized real-shaped NC (the two artifacts in `samples/failed/` are the templates; strip the signature and personal data).
7. Ingestion needs no change if stores keep using the same Gmail labels — Phase 1 already downloads NC XML today; only the parse/apply side changes.

## Gaps

- `hacienda.go.cr` / `cdn.comprobanteselectronicos.go.cr` block automated fetches from this machine (bot-protection pages, HTTP 400/403). Official PDFs were verified via search-indexed content at their canonical URLs; the v4.4 XSD came from the apis.gometa.org mirror (byte-identical namespace/targetNamespace to the official CDN path). Re-verify annex text against the PDFs from a non-blocked network before implementing validation logic.
- No Walmart customer-side NC email evidence exists publicly; none in the local mailbox either.
- The v4.3 XSD itself was unreachable (mirror 404); v4.3 element names are established from real signed v4.3 documents instead.