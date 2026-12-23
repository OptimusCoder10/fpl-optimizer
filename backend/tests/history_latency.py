"""Opt-in J52 measurement. From backend run pytest -q -s tests/history_latency.py.

Rebuilds the disposable test schema. Real population loop, saved envelopes,
no HTTP. Delay only the writer's per-player exchanges, excluding run setup,
the dedicated advisory lock and final status. Report cold prepares separately.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from statistics import mean, median
from time import perf_counter

import pytest
from sqlalchemy import event

from conftest import DEFAULT_TEST_DATABASE_URL, DatabaseTestSettings
from fpl_optimizer.db.session import create_database_engine, create_session_factory
from fpl_optimizer.services import history_population
from test_history_population import FakeClock, FakeFetcher, add_player
from test_player_history import publish_catalog


@pytest.fixture(scope="session", autouse=True)
def require_disposable_database():
    # Fail before the migration fixture resets the schema. No alternate hosts,
    # query-string routing overrides or application URLs.
    if DatabaseTestSettings().test_database_url != DEFAULT_TEST_DATABASE_URL:
        pytest.fail("Use the project's default disposable database for this probe")


@dataclass
class Sample:
    start: float = field(default_factory=perf_counter)
    trips: list[str] = field(default_factory=list)
    checkouts: int = 0
    attempt_s: float = 0
    fetch_s: float = 0
    total_s: float = 0


class LatencyProxy:
    def __init__(self, port, delay_ms):
        self.port = port
        self.delay = delay_ms / 1000
        self.active: Sample | None = None
        self.connections = 0

    async def relay(self, client, downstream):
        self.connections += 1
        try:
            server, upstream = await asyncio.open_connection("127.0.0.1", self.port)
            async with asyncio.TaskGroup() as group:
                requests = group.create_task(self.forward(client, upstream))
                await self.replies(server, downstream)
                # PostgreSQL closes first on Terminate. asyncpg awaits EOF.
                requests.cancel()
        finally:
            downstream.close()
            await downstream.wait_closed()

    @staticmethod
    async def forward(client, upstream):
        try:
            while data := await client.read(65536):
                upstream.write(data)
                await upstream.drain()
        finally:
            upstream.close()
            await upstream.wait_closed()

    async def replies(self, server, downstream):
        # asyncpg awaits ReadyForQuery (Z) for execution, but prepares use
        # Parse/Describe/Flush and finish at RowDescription (T) or NoData (n).
        # Hold only that last frame, never charge per TCP chunk or result row.
        preparing = False
        command = "ready"
        while kind := await server.read(1):
            size = await server.readexactly(4)
            body = await server.readexactly(int.from_bytes(size, "big") - 4)
            trip = None
            if kind == b"t":  # ParameterDescription
                preparing = True
            elif preparing and kind in (b"T", b"n"):
                trip, preparing = "prepare", False
            elif kind == b"C":  # CommandComplete, e.g. INSERT 0 1
                command = body.rstrip(b"\0").split()[0].decode("ascii")
            elif kind == b"I":
                command = "empty"
            elif kind == b"Z":
                trip, command, preparing = command, "ready", False
            if trip and self.active is not None:
                self.active.trips.append(trip)
                if self.delay:
                    await asyncio.sleep(self.delay)
            downstream.write(kind + size + body)
            await downstream.drain()


@pytest.mark.database
@pytest.mark.parametrize("delay_ms", [0, 250])
async def test_history_latency(
    migrated_test_engine, publication_settings, monkeypatch, delay_ms,
):
    season = "4200-01" if not delay_ms else "4201-02"
    setup = await publish_catalog(migrated_test_engine, publication_settings, season)
    for player_id in range(10, 14):  # two catalog players plus four copies
        await add_player(setup, season, player_id)

    proxy = LatencyProxy(migrated_test_engine.url.port, delay_ms)
    samples = []

    class TimedCounts(history_population._StatementCounts):
        """Observe the runner's existing diagnostic boundaries without extra SQL."""

        _phase = None

        @property
        def phase(self):
            return self._phase

        @phase.setter
        def phase(self, value):
            if value == "player_other":
                proxy.active = Sample()
            elif value == "fetch":
                proxy.active.attempt_s = perf_counter() - proxy.active.start
            elif self._phase == "fetch" and value == "other":
                elapsed = perf_counter() - proxy.active.start
                proxy.active.fetch_s = elapsed - proxy.active.attempt_s
            elif self._phase == "commit" and value == "other":
                proxy.active.total_s = perf_counter() - proxy.active.start
                samples.append(proxy.active)
                proxy.active = None
            self._phase = value

    monkeypatch.setattr(history_population, "_StatementCounts", TimedCounts)
    engine = create_database_engine(publication_settings)

    @event.listens_for(engine.sync_engine, "checkout")
    def count_checkouts(_connection, _record, _proxy):
        if proxy.active is not None:
            proxy.active.checkouts += 1

    async with asyncio.timeout(90), asyncio.TaskGroup() as group:
        listener = await asyncio.start_server(
            lambda r, w: group.create_task(proxy.relay(r, w)), "127.0.0.1", 0,
        )
        async with listener:
            port = listener.sockets[0].getsockname()[1]

            @event.listens_for(engine.sync_engine, "do_connect")
            def route_writer(_dialect, _record, _args, kwargs):
                kwargs.update(host="127.0.0.1", port=port, ssl=False)

            try:
                result = await history_population.populate_history(
                    create_session_factory(engine), season, FakeFetcher(),
                    clock=FakeClock().now, budget=timedelta(minutes=5),
                    settings=publication_settings, db_diagnostics=True,
                )
            finally:
                await engine.dispose()

    assert (result.succeeded, result.failed, result.pending) == (6, 0, 0)
    assert len(samples) == 6
    first, *warm = samples
    assert first.trips and warm[0].trips
    assert all(s.trips == warm[0].trips for s in warm)
    assert all(s.checkouts == warm[0].checkouts for s in warm)
    assert all(s.total_s >= len(s.trips) * proxy.delay for s in samples)
    totals = [s.total_s for s in warm]
    print(f"\nadded_ms={delay_ms} writer_connections={proxy.connections}")
    print(f"first_s={first.total_s:.4f} trips={len(first.trips)}", *first.trips)
    print(f"warm_n={len(warm)} checkouts_each={warm[0].checkouts} "
          f"trips={len(warm[0].trips)}", *warm[0].trips)
    print(f"mean_s={mean(totals):.4f} median_s={median(totals):.4f} "
          f"min_s={min(totals):.4f} max_s={max(totals):.4f} "
          f"attempt_mean_s={mean(s.attempt_s for s in warm):.4f} "
          f"fetch_mean_s={mean(s.fetch_s for s in warm):.6f} "
          f"publish_mean_s={mean(s.total_s - s.attempt_s - s.fetch_s for s in warm):.4f}")
