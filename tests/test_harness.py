"""Transport checks. The temporary responder has no event-domain behavior."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Barrier, BrokenBarrierError, Thread

import pytest

from .http_harness import LocalAPI, Request


@pytest.fixture(scope="module")
def responder():
    arrivals = Barrier(2, timeout=2.0)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path == "/overlap":
                # A serial client cannot get two handlers to this point together.
                try:
                    arrivals.wait()
                except BrokenBarrierError:
                    self.send_error(503)
                    return
            response = json.dumps({
                "path": self.path,
                "payload": json.loads(data),
                "marker": self.headers.get("X-Marker"),
                "type": self.headers.get("Content-Type"),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def do_GET(self):
            if self.path == "/no-reply":
                self.close_connection = True
                return
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/missing")
                self.end_headers()
                return
            self.send_error(404)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            with pytest.MonkeyPatch.context() as environment:
                environment.setenv("APP_BASE_URL", f"http://127.0.0.1:{server.server_port}")
                yield
        finally:
            server.shutdown()
            thread.join()


def test_one_request_preserves_body_and_query(responder, local_api):
    reply = local_api.send(Request("POST", "/echo?case=one", {"message": "café"}))
    assert reply.error is None
    assert reply.status == 200
    assert reply.json() == {
        "path": "/echo?case=one", "payload": {"message": "café"},
        "marker": None, "type": "application/json",
    }


def test_pair_reaches_two_live_handlers_and_keeps_each_reply(responder, send_together):
    first = Request("POST", "/overlap", {"value": 11}, {"X-Marker": "left"})
    second = Request("POST", "/overlap", {"value": 22}, {"X-Marker": "right"})
    left, right = send_together(first, second)
    assert (left.status, right.status) == (200, 200)
    for result, sent in ((left, first), (right, second)):
        assert result.json()["marker"] == sent.headers["X-Marker"]
        assert result.json()["payload"] == sent.payload


def test_pair_keeps_http_error_and_missing_reply_distinct(responder, send_together):
    missing, lost = send_together(Request("GET", "/missing"), Request("GET", "/no-reply"))
    assert missing.status == 404
    assert missing.error is None
    assert lost.status is None
    assert lost.error


def test_redirect_is_returned_to_the_caller(responder, local_api):
    reply = local_api.send(Request("GET", "/redirect"))
    assert reply.status == 307
    assert reply.headers["location"] == "/missing"


def test_client_rejects_external_origin():
    with pytest.raises(ValueError, match="loopback"):
        LocalAPI("https://example.invalid")


@pytest.mark.parametrize("path", ["https://example.invalid/", "//example.invalid/path"])
def test_request_cannot_change_origin(path):
    client = LocalAPI("http://127.0.0.1:8000")
    with pytest.raises(ValueError, match="local absolute path"):
        client.send(Request("GET", path))
