"""Phase 2.9C test support: serve an app over a REAL local HTTP socket.

`TestClient` calls the ASGI app in-process. `serve` instead runs the app
under uvicorn (the server the Dockerfile uses) on `127.0.0.1` with an
ephemeral port, in a background thread, and `HttpApi` is a plain
`httpx.Client` talking to it over TCP. Requests go through uvicorn's HTTP
parsing, headers, the network stack and the server's thread pool, as in a
deployment.

`HttpApi` has the same request methods as `TestClient` (both are httpx
clients), so existing flows can run over either transport. `HttpApi.app` is
the served app, for test doubles only (e.g. the in-memory evidence
storage). Loopback only; nothing leaves the machine."""

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import uvicorn


class HttpApi(httpx.Client):
    def __init__(self, base_url: str, app: Any) -> None:
        super().__init__(base_url=base_url, timeout=60.0)
        self.app = app


@contextmanager
def serve(app: Any) -> Iterator[str]:
    """Runs [app] under uvicorn on 127.0.0.1 (ephemeral port); yields its base URL."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("the local HTTP server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        sock.close()


@contextmanager
def http_api(app: Any) -> Iterator[HttpApi]:
    with serve(app) as base_url, HttpApi(base_url, app) as client:
        yield client
