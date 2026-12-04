from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from slack_fakes import RecordingSlack

import pan.frontend.wiring as wiring
from pan.core.errors import SlackPostError
from pan.core.events import StatusChanged
from pan.core.models import (
    AgentSessionStatus,
    Conversation,
    PanConfig,
    StatusState,
    ThreadRecord,
    ThreadSource,
    WorkerStatus,
)
from pan.data.threadmap import FileThreadMap
from pan.frontend.gateway.agent_sessions import refresh_processing_sessions

_NOW = datetime(2026, 7, 16, 10, 0, 0, tzinfo=UTC)
_CHANNEL = "C000TEST"


class FixedClock:
    def now(self) -> datetime:
        return _NOW


def _record(
    thread_ts: str,
    status: WorkerStatus,
    *,
    source: ThreadSource = ThreadSource.SLACK,
    place: str | None = _CHANNEL,
) -> ThreadRecord:
    return ThreadRecord(
        conversation=Conversation(source=source, id=thread_ts, place=place),
        terminal_name=f"pan-{thread_ts.replace('.', '-')}",
        worktree_path=Path("/tmp/wt") / thread_ts,
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


@pytest.fixture
def sessions_logger_capture(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    logger = logging.getLogger("pan.frontend.gateway.agent_sessions")
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger="pan.frontend.gateway.agent_sessions")
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)


def test_refresh_resends_processing_for_tied_slack_threads_that_are_working(
    tmp_path: Path,
) -> None:
    thread_map = FileThreadMap(tmp_path / "threads.json", FixedClock())
    thread_map.tie(_record("1.1", WorkerStatus.SPAWNING))
    thread_map.tie(_record("1.2", WorkerStatus.RUNNING))
    for idx, status in enumerate(
        (WorkerStatus.IDLE, WorkerStatus.BLOCKED, WorkerStatus.DONE, WorkerStatus.FAILED)
    ):
        thread_map.tie(_record(f"2.{idx}", status))
    thread_map.tie(_record("3.1", WorkerStatus.RUNNING))
    thread_map.untie(Conversation.slack("3.1"))
    thread_map.tie(_record("4.1", WorkerStatus.RUNNING, source=ThreadSource.TELEGRAM, place="tg:1"))
    thread_map.tie(_record("5.1", WorkerStatus.RUNNING, place=None))
    slack = RecordingSlack()

    refreshed = refresh_processing_sessions(slack, thread_map)

    assert refreshed == 2
    assert sorted(slack.session_statuses) == [
        (_CHANNEL, "1.1", AgentSessionStatus.PROCESSING),
        (_CHANNEL, "1.2", AgentSessionStatus.PROCESSING),
    ]


@pytest.mark.usefixtures("sessions_logger_capture")
def test_refresh_logs_a_failed_thread_and_goes_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    thread_map = FileThreadMap(tmp_path / "threads.json", FixedClock())
    thread_map.tie(_record("1.1", WorkerStatus.RUNNING))
    slack = RecordingSlack()
    slack.session_status_error = SlackPostError("down")

    refreshed = refresh_processing_sessions(slack, thread_map)

    assert refreshed == 0
    assert any("SlackPostError" in record.getMessage() for record in caplog.records)


@pytest.mark.usefixtures("sessions_logger_capture")
def test_refresh_with_an_unreadable_thread_map_sends_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    threads_path = tmp_path / "threads.json"
    threads_path.write_text("{not json")
    slack = RecordingSlack()

    refreshed = refresh_processing_sessions(slack, FileThreadMap(threads_path, FixedClock()))

    assert (refreshed, slack.session_statuses) == (0, [])
    assert any("could not read the thread map" in record.getMessage() for record in caplog.records)


def _config(tmp_path: Path, slack: dict[str, object] | None = None) -> PanConfig:
    raw: dict[str, object] = {
        "orchestrator": {"cwd": str(tmp_path / "pan"), "worktree_base": str(tmp_path / "wt")},
        "paths": {
            "inbox": str(tmp_path / "inbox"),
            "threads": str(tmp_path / "threads.json"),
            "credentials": str(tmp_path / "creds.json"),
        },
    }
    if slack is not None:
        raw["slack"] = slack
    return PanConfig.model_validate(raw)


@pytest.mark.parametrize(
    "slack, expected", [(None, False), ({"agent_sessions": True}, True)], ids=["default", "on"]
)
def test_agent_sessions_is_off_unless_configured(
    tmp_path: Path, slack: dict[str, object] | None, expected: bool
) -> None:
    assert _config(tmp_path, slack).slack.agent_sessions is expected


@pytest.mark.parametrize("agent_sessions", [False, True], ids=["off", "on"])
def test_the_wired_slack_reporter_sets_session_status_only_when_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent_sessions: bool
) -> None:
    slack = RecordingSlack()
    monkeypatch.setattr(wiring, "build_slack_adapter", lambda config, clock: slack)
    wired = wiring.Wiring(_config(tmp_path, {"agent_sessions": agent_sessions}))
    status = StatusChanged(state=StatusState.WORKING, session_name="pan-7", updated_at=_NOW)

    wired.slack_reporter.report(Conversation.slack("1.1", _CHANNEL), status)

    expected = [(_CHANNEL, "1.1", AgentSessionStatus.PROCESSING)] if agent_sessions else []
    assert slack.session_statuses == expected


@pytest.mark.parametrize("agent_sessions", [False, True], ids=["off", "on"])
def test_the_gateway_refreshes_working_sessions_only_when_configured(
    tmp_path: Path, agent_sessions: bool
) -> None:
    wired = wiring.Wiring(_config(tmp_path, {"agent_sessions": agent_sessions}))
    wired.thread_map.tie(_record("1.1", WorkerStatus.RUNNING))
    slack = RecordingSlack()

    refresh = wired.start_agent_session_refresh(slack)
    try:
        expected = [(_CHANNEL, "1.1", AgentSessionStatus.PROCESSING)] if agent_sessions else []
        assert slack.session_statuses == expected
        assert (refresh is not None) is agent_sessions
    finally:
        if refresh is not None:
            refresh.cancel()
