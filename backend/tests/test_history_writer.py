"""J52 transaction and disconnect checks against disposable PostgreSQL."""

import asyncio
from datetime import timedelta
import logging

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from fpl_optimizer.db.models import CacheMetadata, PlayerFixtureHistory
from fpl_optimizer.schemas.fetch import FetchFailure
from fpl_optimizer.services import history_population, player_history
from test_history_population import add_player, checkpoints, population
from test_player_history import make_synthetic_double_history_row, publish_catalog


pytestmark = pytest.mark.database


async def _published(session, season):
    """Read the first player's rows and success evidence, excluding retry fields."""
    rows = (await session.execute(
        select(PlayerFixtureHistory.__table__).where(
            PlayerFixtureHistory.season_id == season,
            PlayerFixtureHistory.player_id == 1,
        ).order_by(PlayerFixtureHistory.fixture_id)
    )).all()
    state = await session.get(CacheMetadata, (season, "history/player/1"))
    summary = await session.get(CacheMetadata, (season, "history"))
    return {
        "coverage": state.covered_fixture_ids,
        "finalized": state.covered_finalized_fixture_ids,
        "dependencies": state.fixture_dependencies,
        "player_version": state.publication_version,
        "history_version": summary.publication_version,
        "success": state.last_success_at,
        "observed": state.source_observed_at,
        "due": state.history_due_at,
        "rows": rows,
    }


async def test_rollback_preserves_previous_publication(
    population, migrated_test_engine, publication_settings, monkeypatch,
):
    factory, season, clock, fetcher, run = population
    await publish_catalog(migrated_test_engine, publication_settings, season,
                          double_gameweek=True)
    assert (await run()).succeeded == 2
    async with factory() as reader:
        before = await _published(reader, season)
    clock.advance(timedelta(days=1))

    async def changed(player_id):
        payload = await fetcher(player_id)
        row = payload["history"][0]
        row["value"] += 1
        payload["history"].append(make_synthetic_double_history_row(row))
        return payload

    write = player_history._write_player_history
    staged = []

    async def fail_after_checkpoint(session, envelope, publication, **kwargs):
        await write(session, envelope, publication, **kwargs)
        if publication.player_id == 1:
            staged.append(await _published(session, season))
        raise RuntimeError("failure after all writes")

    monkeypatch.setattr(player_history, "_write_player_history", fail_after_checkpoint)
    assert (await run(fetch=changed)).failed == 2
    assert before["coverage"] == [1] and staged[0]["coverage"] == [1, 999]
    assert staged[0]["history_version"] == before["history_version"] + 1
    async with factory() as reader:
        assert await _published(reader, season) == before


async def test_separate_reader_sees_only_complete_publications(population, monkeypatch):
    factory, season, _, _, run = population
    write_rows = player_history._write_history_rows
    commit = AsyncSession.commit
    observations = []

    async def observe():
        async with factory() as reader:
            rows = (await reader.scalars(select(PlayerFixtureHistory).where(
                PlayerFixtureHistory.season_id == season,
            ))).all()
            states = (await reader.scalars(select(CacheMetadata).where(
                CacheMetadata.season_id == season,
                CacheMetadata.key.startswith("history/player/"),
                CacheMetadata.last_success_at.is_not(None),
            ))).all()
            summary = await reader.get(CacheMetadata, (season, "history"))
            observations.append((len(rows), len(states),
                                 summary.publication_version if summary else 0))

    async def after_rows(session, rows):
        await write_rows(session, rows)
        await observe()

    async def at_commit(session):
        await observe()
        await commit(session)
        await observe()

    monkeypatch.setattr(player_history, "_write_history_rows", after_rows)
    monkeypatch.setattr(AsyncSession, "commit", at_commit)
    assert (await run()).succeeded == 2
    assert observations == [
        (0, 0, 0), (0, 0, 0), (1, 1, 1),
        (1, 1, 1), (1, 1, 1), (2, 2, 2),
    ]


@pytest.mark.parametrize("failure", ["fetch", "publication", "cancel"])
async def test_attempt_is_durable_before_fetch_and_after_failure(
    population, monkeypatch, failure,
):
    factory, season, clock, fetcher, run = population
    started = clock.now()
    visible = []
    write = player_history._write_player_history

    async def fetch(player_id):
        if player_id == 1:
            visible.append((await checkpoints(factory, season))[1].last_attempt_at)
            clock.advance(timedelta(seconds=10))
            if failure == "fetch":
                raise RuntimeError("fetch failed")
            if failure == "cancel":
                raise asyncio.CancelledError()
        return await fetcher(player_id)

    async def fail_first(session, envelope, publication, **kwargs):
        version = await write(session, envelope, publication, **kwargs)
        if publication.player_id == 1:
            raise RuntimeError("publication failed")
        return version

    monkeypatch.setattr(player_history, "_write_player_history", fail_first)
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run(fetch=fetch)
    else:
        result = await run(fetch=fetch)
        assert (result.failed, result.succeeded) == (1, 1)
    assert visible == [started]
    state = (await checkpoints(factory, season))[1]
    assert state.last_attempt_at == started and state.last_success_at is None
    if failure == "cancel":
        assert state.next_retry_at is None
    else:
        assert state.last_error_category == failure
        assert state.retry_count == 1
        assert state.next_retry_at == clock.now() + timedelta(minutes=30)


async def test_only_attempts_use_autocommit_and_every_write_reuses_writer(population):
    factory, _, _, fetcher, run = population
    fetcher.fail_ids.add(1)
    engine = factory.kw["bind"].sync_engine
    writes = []

    def inspect_write(conn, _cursor, _sql, _params, context, _many):
        if context.isupdate or context.isinsert:
            writes.append((conn, conn.connection.dbapi_connection.autocommit))

    event.listen(engine, "before_cursor_execute", inspect_write)
    try:
        result = await run()
    finally:
        event.remove(engine, "before_cursor_execute", inspect_write)
    assert (result.failed, result.succeeded) == (1, 1)
    # After setup: attempt, failure record, attempt, rows, checkpoint/version.
    assert [auto for _, auto in writes[-5:]] == [True, False, True, False, False]
    assert len({conn for conn, _ in writes}) == 1


@pytest.mark.parametrize("outcome", ["before", "after", "refused"])
async def test_dropped_writer_rechecks_identity_without_replaying(
    population, monkeypatch, outcome,
):
    factory, season, clock, fetcher, run = population
    engine = factory.kw["bind"].sync_engine
    dialect = engine.dialect
    commit = dialect.do_commit
    session_commit = AsyncSession.commit
    prove = history_population.require_same_database
    verified = []
    invalidated = []
    commits = []

    async def track_proof(lock, writer):
        await prove(lock, writer)
        if verified and outcome == "refused":
            raise ValueError("replacement identity refused")
        verified.append((lock, (await writer.get_raw_connection()).driver_connection))

    def drop_on_commit(connection):
        if outcome == "after":
            commit(connection)
        # Lose the actual socket, including the case where PostgreSQL has
        # committed but the application never receives confirmation.
        connection.driver_connection.terminate()
        raise dialect.dbapi.InterfaceError("connection is closed")

    async def intercept_first_commit(session):
        writer = await session.connection()
        commits.append((await writer.get_raw_connection()).driver_connection)
        if len(commits) == 1:
            with monkeypatch.context() as patch:
                patch.setattr(dialect, "do_commit", drop_on_commit)
                await session_commit(session)
        else:
            await session_commit(session)

    def on_invalidate(connection, _record, _error):
        invalidated.append(connection.driver_connection)

    monkeypatch.setattr(history_population, "require_same_database", track_proof)
    monkeypatch.setattr(AsyncSession, "commit", intercept_first_commit)
    event.listen(engine, "invalidate", on_invalidate)
    try:
        if outcome == "refused":
            with pytest.raises(ValueError, match="replacement identity refused"):
                await run()
            assert fetcher.calls == [1]
            assert invalidated == commits
            states = await checkpoints(factory, season)
            assert states[1].last_attempt_at == clock.now()
            assert states[1].last_success_at is states[1].next_retry_at is None
            assert states[5].last_attempt_at is None
            return
        result = await run()
    finally:
        event.remove(engine, "invalidate", on_invalidate)

    assert fetcher.calls == [1, 5]
    assert len(commits) == 2 and commits[0] is not commits[1]
    assert invalidated == [commits[0]]
    assert len(verified) == 2
    assert [driver for _, driver in verified] == commits
    assert verified[0][0] is verified[1][0]
    states = await checkpoints(factory, season)
    assert states[5].last_success_at == clock.now()
    assert states[1].last_attempt_at == clock.now()
    if outcome == "after":
        assert (result.succeeded, result.failed, result.pending) == (2, 0, 0)
        assert states[1].last_success_at == clock.now()
        assert states[1].next_retry_at is None
        assert states[5].publication_version == 2
    else:
        assert (result.succeeded, result.failed, result.pending) == (1, 1, 1)
        assert states[1].last_success_at is None
        assert states[1].next_retry_at == clock.now() + timedelta(minutes=30)
        assert states[5].publication_version == 1
    fetcher.calls.clear()
    await run()
    assert fetcher.calls == []


async def test_failure_log_only_reports_allowlisted_counts(population, caplog):
    factory, season, clock, _, run = population
    caplog.set_level(logging.INFO, logger=history_population.__name__)
    await add_player(factory, season, 910001)
    await add_player(factory, season, 920002)
    assert (await run()).succeeded == 4
    assert "History failures:" not in caplog.text
    clock.advance(timedelta(days=1))

    async def fail(player_id):
        if player_id == 910001:
            raise FetchFailure("SECRET name 910001")
        if player_id == 920002:
            raise RuntimeError("PRIVATE 920002 exception text")
        raise FetchFailure("transient_failure")

    assert (await run(fetch=fail)).failed == 4
    assert [line for line in caplog.messages if line.startswith("History failures:")] == [
        "History failures: failed=4 fetch=1 transient_failure=2 unknown=1",
    ]
    for marker in ("SECRET", "PRIVATE", "910001", "920002", "exception text"):
        assert marker not in caplog.text
    state = (await checkpoints(factory, season))[910001]
    assert state.last_error_category == "unknown"
    assert state.last_error == "Player history unknown failed"
