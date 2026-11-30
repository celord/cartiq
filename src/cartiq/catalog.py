import json
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol
from urllib.parse import urlencode
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class CatalogProduct:
    name: str
    brand: str | None = None
    size: str | None = None
    url: str | None = None
    latest_price: Decimal | None = None


class StoreCatalog(Protocol):
    def lookup_key(self, code_type: str, code: str) -> str | None: ...

    def lookup(self, key: str) -> CatalogProduct | None: ...


def walmart_ean13(code: str) -> str:
    """Convert Walmart's Tipo 03 commercial code to a 13-digit EAN."""
    if not 2 <= len(code) <= 13 or not code.isascii() or not code.isdigit():
        raise ValueError("Invalid Walmart commercial code")
    body = code[1:].zfill(12)
    weighted_sum = sum(
        int(digit) * (1 if i % 2 == 0 else 3) for i, digit in enumerate(body)
    )
    return body + str(-weighted_sum % 10)


class RequestThrottle:
    """Space request starts across catalog adapters sharing this throttle."""

    def __init__(self, interval: float = 1.0):
        self.interval = interval
        self._lock = threading.Lock()
        self._last_request: float | None = None

    def wait(self) -> None:
        with self._lock:
            if self._last_request is not None:
                time.sleep(
                    max(0, self.interval - (time.monotonic() - self._last_request))
                )
            self._last_request = time.monotonic()


_shared_throttle = RequestThrottle()

USER_AGENT = "cartiq/0.1 (grocery invoice product matcher)"


class WalmartCatalog:
    def __init__(
        self,
        base_url: str = "https://www.walmart.co.cr",
        *,
        throttle: RequestThrottle = _shared_throttle,
        timeout: float = 10,
    ):
        self.base_url = base_url.rstrip("/")
        self.throttle = throttle
        self.timeout = timeout

    def lookup_key(self, code_type: str, code: str) -> str | None:
        return walmart_ean13(code) if code_type == "03" else None

    def lookup(self, key: str) -> CatalogProduct | None:
        query = urlencode({"fq": f"alternateIds_Ean:{key}"})
        request = Request(
            f"{self.base_url}/api/catalog_system/pub/products/search?{query}",
            headers={"User-Agent": USER_AGENT},
        )
        self.throttle.wait()
        with urlopen(request, timeout=self.timeout) as response:
            products = json.load(response, parse_float=Decimal)
        if not isinstance(products, list):
            raise TypeError("Unexpected VTEX response")
        for product in products:
            for item in product.get("items", []):
                if item.get("ean") != key:
                    continue
                size = product.get("Tamaño")
                if isinstance(size, list):
                    size = size[0] if size else None
                sellers = item.get("sellers") or []
                offer = sellers[0].get("commertialOffer", {}) if sellers else {}
                price = offer.get("Price")
                return CatalogProduct(
                    name=product["productName"],
                    brand=product.get("brand"),
                    size=size,
                    url=product.get("link"),
                    latest_price=Decimal(str(price)) if price is not None else None,
                )
        return None


class PriceSmartCatalog:
    """Bloomreach Discovery adapter for pricesmart.com.

    The item number on the Factura Electronica (CodigoComercial Tipo 01) is
    the Bloomreach ``pid``. The endpoint and its public client keys were
    derived from the site's own front end (research #4) and may rotate;
    ``price_CR`` is an integer in minor units (``fractionDigits`` decimals).
    """

    ACCOUNT_ID = "7024"
    AUTH_KEY = "ev7libhybjg5h1d1"
    DOMAIN_KEY = "pricesmart_bloomreach_io_es"

    def __init__(
        self,
        base_url: str = "https://www.pricesmart.com",
        *,
        throttle: RequestThrottle = _shared_throttle,
        timeout: float = 10,
    ):
        self.base_url = base_url.rstrip("/")
        self.throttle = throttle
        self.timeout = timeout

    def lookup_key(self, code_type: str, code: str) -> str | None:
        return code if code_type == "01" else None

    def lookup(self, key: str) -> CatalogProduct | None:
        search = [
            {
                "q": key,
                "rows": 10,
                "start": 0,
                "account_id": self.ACCOUNT_ID,
                "auth_key": self.AUTH_KEY,
                "domain_key": self.DOMAIN_KEY,
                "search_type": "keyword",
                "request_id": 1,
                "url": f"{self.base_url}/es-cr/busqueda",
                "ref_url": f"{self.base_url}/es-CR",
                "view_id": "CR",
                "fl": "pid,title,brand,currency,price_CR,fractionDigits",
            }
        ]
        request = Request(
            f"{self.base_url}/api/br_discovery/getProductsByKeyword",
            data=json.dumps(search).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        self.throttle.wait()
        with urlopen(request, timeout=self.timeout) as response:
            body = json.load(response)
        docs = body.get("response", {}).get("docs") if isinstance(body, dict) else None
        if not isinstance(docs, list):
            raise TypeError("Unexpected Bloomreach response")
        for doc in docs:
            if str(doc.get("pid")) != key:
                continue
            price = doc.get("price_CR")
            fraction_digits = int(doc.get("fractionDigits", 2))
            return CatalogProduct(
                name=doc["title"],
                brand=doc.get("brand"),
                # The site's product-page URL pattern is not derivable from
                # the API doc and SSR returns 500 to anonymous clients, so
                # no URL is stored rather than a fabricated one.
                latest_price=(
                    Decimal(str(price)).scaleb(-fraction_digits)
                    if price is not None
                    else None
                ),
            )
        return None
