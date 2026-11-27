"""Phase 2.9F (R10): an unresponsive database must not hang the probes, and
an exhausted connection pool is a 503, not a 500.

A pooled connection's pre-ping (`SELECT 1`) runs over an already-open socket
that has no read timeout, so before 2.9F a database that stopped answering
made `/health` and `/ready` wait until the operating system gave up on TCP
(minutes). `FreezeProxy` reproduces that on loopback: it relays bytes between
the app and the disposable PostgreSQL and, when frozen, keeps every socket
open but forwards nothing (a hung server that still acknowledges TCP).

What is NOT bounded (documented residual risk, not asserted here): a request
already waiting on a pooled connection when the server hangs waits until the
server answers again."""

import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from app.db.session import Database
from tests.http_server import HttpApi, http_api
from tests.production_auth import ops
from tests.test_http_integration import PG_URL, _production, migrated  # noqa: F401 - fixture

API = "/api/v1"
PROBE_BOUND_SECONDS = 6.0  # connect_timeout is 1 s here; generous for a loaded machine
ONLY_POSTGRES = pytest.mark.parametrize("migrated", ["postgres"], indirect=True)


class FreezeProxy:
    """A loopback TCP relay to `target` that can stop forwarding without closing anything."""

    def __init__(self, target: tuple[str, int]) -> None:
        self._target = target
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._running = threading.Event()
        self._running.set()
        self._flowing = threading.Event()
        self._flowing.set()
        self._sockets: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def freeze(self) -> None:
        self._flowing.clear()

    def thaw(self) -> None:
        self._flowing.set()

    def close(self) -> None:
        self._running.clear()
        self._flowing.set()
        for sock in [self._listener, *self._sockets]:
            try:
                sock.close()
            except OSError:
                pass

    def _accept(self) -> None:
        while self._running.is_set():
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            self._sockets.append(client)
            threading.Thread(target=self._connect, args=(client,), daemon=True).start()

    def _connect(self, client: socket.socket) -> None:
        self._flowing.wait()  # a frozen server accepts the TCP connection but never answers
        try:
            upstream = socket.create_connection(self._target)
        except OSError:
            client.close()
            return
        self._sockets.append(upstream)
        threading.Thread(target=self._pump, args=(client, upstream), daemon=True).start()
        threading.Thread(target=self._pump, args=(upstream, client), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket) -> None:
        try:
            while self._running.is_set():
                data = source.recv(65536)
                if not data:
                    break
                self._flowing.wait()  # hold the bytes while frozen
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, sink):
                try:
                    sock.close()
                except OSError:
                    pass


@pytest.fixture
def frozen_postgres(migrated: Database) -> Iterator[tuple[FreezeProxy, Database]]:  # noqa: F811
    """The migrated disposable PostgreSQL, reached by the app only through a FreezeProxy."""
    url = make_url(PG_URL)
    proxy = FreezeProxy((url.host or "127.0.0.1", url.port or 5432))
    proxied = Database(url.set(port=proxy.port).render_as_string(hide_password=False), connect_timeout_seconds=1)
    try:
        yield proxy, proxied
    finally:
        proxy.thaw()
        proxied.dispose()
        proxy.close()


def _timed(api: HttpApi, path: str, **kwargs: Any) -> tuple[Any, float]:
    started = time.monotonic()
    response = api.get(path, timeout=30.0, **kwargs)
    return response, time.monotonic() - started


@ONLY_POSTGRES
def test_probes_answer_promptly_while_the_database_hangs(frozen_postgres: tuple[FreezeProxy, Database]) -> None:
    proxy, database = frozen_postgres
    with http_api(_production(database)) as api:
        # Warm the pool: a data route (request session) and both probes.
        assert api.get(f"{API}/operations/jobs", headers=ops()).status_code == 200
        assert api.get("/health").json()["database"] == "ok"
        assert api.get("/ready").status_code == 200
        proxy.freeze()
        try:
            live, live_seconds = _timed(api, "/health")
            ready, ready_seconds = _timed(api, "/ready")
        finally:
            proxy.thaw()
    assert live_seconds < PROBE_BOUND_SECONDS, f"/health took {live_seconds:.1f}s"
    assert (live.status_code, live.json()["database"]) == (200, "unavailable")
    assert ready_seconds < PROBE_BOUND_SECONDS, f"/ready took {ready_seconds:.1f}s"
    assert ready.status_code == 503 and ready.json()["checks"]["database"] == "unavailable"


@ONLY_POSTGRES
def test_everything_recovers_without_a_restart(frozen_postgres: tuple[FreezeProxy, Database]) -> None:
    proxy, database = frozen_postgres
    with http_api(_production(database)) as api:
        assert api.get(f"{API}/operations/jobs", headers=ops()).status_code == 200
        proxy.freeze()
        try:
            _timed(api, "/health")
        finally:
            proxy.thaw()
        live = api.get("/health")
        ready = api.get("/ready")
        data = api.get(f"{API}/operations/jobs", headers=ops())
    assert (live.status_code, live.json()["database"]) == (200, "ok")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"
    assert data.status_code == 200


def test_the_reachability_check_never_uses_a_pooled_connection() -> None:
    database = Database("postgresql+psycopg://u:p@127.0.0.1:1/x", connect_timeout_seconds=1)
    try:
        assert isinstance(database.probe_engine.pool, NullPool)
        assert database.probe_engine is not database.engine
        assert database.is_reachable() is False  # refused, within the connect timeout
    finally:
        database.dispose()


def _driver_arguments(engine: Any) -> dict[str, Any]:
    """The keyword arguments the engine hands to the driver on a connection attempt."""
    seen: dict[str, Any] = {}

    @event.listens_for(engine, "do_connect")
    def capture(dialect: Any, record: Any, cargs: Any, cparams: dict[str, Any]) -> None:
        seen.update(cparams)

    try:
        with engine.connect():
            pass
    except Exception:  # noqa: BLE001 - port 1 refuses; only the attempt's arguments matter
        pass
    return seen


def test_postgres_connections_bound_a_lost_network() -> None:
    database = Database("postgresql+psycopg://u:p@127.0.0.1:1/x", connect_timeout_seconds=3)
    try:
        for engine in (database.engine, database.probe_engine):
            args = _driver_arguments(engine)
            assert args["connect_timeout"] == 3
            assert args["keepalives"] == 1 and args["keepalives_idle"] == 30
            assert args["keepalives_interval"] == 10 and args["keepalives_count"] == 3
            assert args["tcp_user_timeout"] == 15000
    finally:
        database.dispose()


def test_sqlite_keeps_its_plain_connections(tmp_path: Any) -> None:
    database = Database(f"sqlite:///{tmp_path / 'plain.db'}")
    try:
        assert database.is_reachable() is True
        assert "keepalives" not in _driver_arguments(database.engine)
    finally:
        database.dispose()


def test_an_exhausted_connection_pool_is_a_503(migrated: Database) -> None:  # noqa: F811
    url = migrated.engine.url.render_as_string(hide_password=False)
    database = Database(url)
    database.engine.dispose()
    database.engine = create_engine(url, pool_size=1, max_overflow=0, pool_timeout=0.5)
    database.session_factory.configure(bind=database.engine)
    try:
        with http_api(_production(database)) as api, database.engine.connect():  # holds the only connection
            data = api.get(f"{API}/operations/jobs", headers=ops())
            live = api.get("/health")  # the probe has its own connection
        assert (data.status_code, data.json()["error"]["code"]) == (503, "unavailable")
        assert (live.status_code, live.json()["database"]) == (200, "ok")
    finally:
        database.dispose()
