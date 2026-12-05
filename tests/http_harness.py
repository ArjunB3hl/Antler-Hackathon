"""Small HTTP client for contract tests against a running local app."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPMessage, HTTPSConnection
import json
from threading import Barrier
from time import monotonic
from urllib.parse import urlsplit


_NO_BODY = object()


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    payload: object = field(default=_NO_BODY, repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class Reply:
    status: int | None
    body: bytes = field(repr=False)
    elapsed_ms: float
    error: str | None = None
    headers: HTTPMessage = field(default_factory=HTTPMessage, repr=False)

    def json(self):
        return json.loads(self.body)


class LocalAPI:
    def __init__(self, base_url: str, timeout: float = 5.0):
        origin = urlsplit(base_url)
        if origin.scheme not in {"http", "https"} or origin.hostname not in {
            "127.0.0.1", "localhost", "::1"
        }:
            raise ValueError("APP_BASE_URL must be a loopback HTTP or HTTPS origin")
        if origin.username is not None or origin.password is not None:
            raise ValueError("Supply fixture credentials in per-request headers")
        if origin.path not in {"", "/"} or origin.query or origin.fragment:
            raise ValueError("Put the request path on Request, not APP_BASE_URL")
        self._host = origin.hostname
        self._port = origin.port
        self._connection = HTTPSConnection if origin.scheme == "https" else HTTPConnection
        self._timeout = timeout

    def send(self, request: Request) -> Reply:
        if not request.path.startswith("/") or request.path.startswith("//") or "#" in request.path:
            raise ValueError("Use a local absolute path with an optional query string")
        headers = request.headers.copy()
        body = None
        if request.payload is not _NO_BODY:
            body = json.dumps(request.payload, allow_nan=False).encode("utf-8")
            if not any(name.lower() == "content-type" for name in headers):
                headers["Content-Type"] = "application/json"

        connection = self._connection(self._host, self._port, timeout=self._timeout)
        started = monotonic()
        try:
            connection.request(request.method, request.path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read()
            return Reply(
                response.status,
                data,
                (monotonic() - started) * 1000,
                headers=response.headers,
            )
        except (HTTPException, OSError) as exc:
            # A lost reply can follow a committed write. Let the caller reconcile it.
            return Reply(None, b"", (monotonic() - started) * 1000, type(exc).__name__)
        finally:
            connection.close()

    def send_together(self, first: Request, second: Request) -> tuple[Reply, Reply]:
        ready = Barrier(2, timeout=5.0)

        def send_when_ready(request: Request) -> Reply:
            ready.wait()
            return self.send(request)

        with ThreadPoolExecutor(max_workers=2) as workers:
            left = workers.submit(send_when_ready, first)
            right = workers.submit(send_when_ready, second)
            return left.result(), right.result()
