from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    def header(self, name: str) -> str | None:
        """Case-insensitive header lookup."""
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return None


class HttpError(Exception):
    """A request could not be completed (DNS, connection, timeout, bad URL)."""


class HttpSource(Protocol):
    def head(self, url: str) -> HttpResponse: ...

    def get(self, url: str) -> HttpResponse: ...


class UrllibHttpSource:
    """HttpSource over urllib; HTTP statuses are responses, transport faults HttpError."""

    def __init__(
        self,
        *,
        timeout: float = 120.0,
        user_agent: str = "cartiq/0.1 (+https://github.com/celord/cartiq)",
    ):
        self.timeout = timeout
        self.user_agent = user_agent

    def head(self, url: str) -> HttpResponse:
        return self._request("HEAD", url)

    def get(self, url: str) -> HttpResponse:
        return self._request("GET", url)

    def _request(self, method: str, url: str) -> HttpResponse:
        request = Request(url, method=method, headers={"User-Agent": self.user_agent})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return HttpResponse(
                    response.status, dict(response.headers), response.read()
                )
        except HTTPError as error:
            return HttpResponse(error.code, dict(error.headers or {}), error.read())
        except (URLError, OSError, ValueError) as error:
            raise HttpError(f"{method} {url} failed: {error}") from error


class FakeHttpSource:
    """In-memory HTTP source, for development and tests (not a real client).

    Set ``head_response``/``get_response`` to an HttpResponse, or to an
    exception instance to have the call raise it; every call is recorded.
    """

    def __init__(
        self,
        head_response: HttpResponse | Exception | None = None,
        get_response: HttpResponse | Exception | None = None,
    ):
        self.head_response = head_response
        self.get_response = get_response
        self.calls: list[tuple[str, str]] = []

    def head(self, url: str) -> HttpResponse:
        self.calls.append(("HEAD", url))
        return _deliver(self.head_response)

    def get(self, url: str) -> HttpResponse:
        self.calls.append(("GET", url))
        return _deliver(self.get_response)


def _deliver(response: HttpResponse | Exception | None) -> HttpResponse:
    if isinstance(response, Exception):
        raise response
    if response is None:
        raise HttpError("no response configured")
    return response
