from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from git_worktree_fakes import FakeGitWorktree
from inbox_fakes import FakeInboxDirectory
from project_map_fakes import FakeProjectMapSource, UnavailableProjectMapSource
from pydantic import SecretStr
from service_manager_fakes import FakeServiceManager
from slack_fakes import RecordingSlack
from terminal_host_fakes import FakeTerminalHost, make_terminal
from typer.testing import CliRunner

import pan.frontend.cli as cli
import pan.frontend.wiring as wiring
from pan.backend.confirmations import FilePendingConfirmations, confirmations_path
from pan.backend.directive import asks_to_discard
from pan.core.errors import (
    BriefUnavailableError,
    ConfigMissingError,
    ConfigNotFoundError,
    CredentialsError,
    DiscardNotRequestedError,
    GitWorktreeError,
    InboxError,
    InterruptNotRequestedError,
    NoExactMatchError,
    NotPanSessionError,
    PanError,
    PrivateMessageError,
    ProjectMapUnavailableError,
    ServiceError,
    SessionBusyError,
    SlackPostError,
    SpawnError,
    TargetAmbiguousError,
    TargetBlockedError,
    TargetNotFoundError,
    TelegramPostError,
    TerminalGoneError,
    TerminalHostError,
    TerminalNameTakenError,
    ThreadNotFoundError,
    UnansweredQuestionError,
    UnauthorizedSenderError,
    UnsafeWorktreeError,
    UnsavedWorkError,
    XSourceRefusedError,
)
from pan.core.events import ThreadNotice, ThreadNoticeReason
from pan.core.models import (
    AgentStatus,
    BranchStatus,
    ConfirmationCandidate,
    Conversation,
    InboxItem,
    LaunchdJobState,
    PanConfig,
    PendingConfirmation,
    ReplyMode,
    RequestOrigin,
    SessionRole,
    SessionSummary,
    SlackCredentials,
    TelegramConfig,
    TelegramCredentials,
    ThreadRecord,
    ThreadSource,
    WorkerStatus,
    WorktreeStatus,
)
from pan.data.adapters.hc import HcError, ShellHcAdapter
from pan.data.desk_instructions import DESK_INSTRUCTIONS_PATH
from pan.data.drained import FileDrainedLog, drained_log_path
from pan.data.inbox import FileInboxStore
from pan.data.threadmap import FileThreadMap
from pan.frontend.slack_render import (
    NOT_SENT_REPLY,
    UNUSABLE_ITEM_REPLY,
)
from pan.utils.clock import SystemClock
from pan.utils.credentials import save_credentials, save_telegram_credentials

runner = CliRunner()

FAKE_BOT_TOKEN = "xoxb-fake-cli-bottoken"
FAKE_APP_TOKEN = "xapp-fake-cli-apptoken"


def _make_config(tmp_path: Path) -> PanConfig:
    return PanConfig.model_validate(
        {
            "orchestrator": {
                "cwd": str(tmp_path / "pan"),
                "worktree_base": str(tmp_path / "wt"),
                "app_space": "sp42",
            },
            "paths": {
                "inbox": str(tmp_path / "inbox"),
                "threads": str(tmp_path / "threads.json"),
                "credentials": str(tmp_path / "creds.json"),
            },
        }
    )


def _item(event_id: str) -> InboxItem:
    return InboxItem(
        id=event_id,
        author="U1",
        conversation=Conversation.slack("1718000000.000200", "C1"),
        is_thread_reply=False,
        raw_text="do it",
        received_at=datetime(2026, 7, 16, 10, 0, 0, tzinfo=UTC),
    )


def _record(
    thread_ts: str, worktree_path: Path = Path("/tmp/wt"), terminal_address: str = "t12"
) -> ThreadRecord:
    now = datetime(2026, 7, 16, 10, 0, 0, tzinfo=UTC)
    return ThreadRecord(
        conversation=Conversation.slack(thread_ts, "C1"),
        terminal_name="pan-task",
        terminal_address=terminal_address,
        worktree_path=worktree_path,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.parametrize(
    "raw_text, expected_text",
    [
        ("do it", "do it"),
        ("<@U000TEST> to ocr: rerun it, reply in slack", "to ocr: rerun it, reply in slack"),
        ("<@U000TEST> done \u2014discard\n*Sent using* <@U000TEST|Claude>", "done --discard"),
    ],
    ids=["plain", "mention-removed", "signature-and-phone-dash"],
)
def test_inbox_drain_json_emits_the_item_its_text_tie_and_question(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_text: str, expected_text: str
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    FileInboxStore(config.paths.inbox).append(
        _item("Ev1").model_copy(update={"raw_text": raw_text})
    )

    result = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    assert result.exit_code == 0
    (entry,) = json.loads(result.stdout)
    assert set(entry) == {"item", "text", "tie", "open_question"}
    # The orchestrator's skill reads these flat fields by name: the item's JSON is a contract.
    assert entry["item"] == {
        "id": "Ev1",
        "slack_user": "U1",
        "channel": "C1",
        "thread_ts": "1718000000.000200",
        "is_thread_reply": False,
        "raw_text": raw_text,
        "received_at": "2026-07-16T10:00:00Z",
        "source": "slack",
        "mentioned": True,
    }
    assert entry["text"] == expected_text
    assert entry["tie"] is None
    assert entry["open_question"] is None
    # Drain emptied the store.
    assert FileInboxStore(config.paths.inbox).drain() == []


def test_inbox_drain_reads_an_item_an_older_gateway_wrote_with_a_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    # The flat shape a gateway wrote before Conversation existed, with the route it then added.
    raw_item = {
        "id": "Ev1",
        "slack_user": "U1",
        "channel": "C1",
        "thread_ts": "1718000000.000200",
        "is_thread_reply": False,
        "raw_text": "do it",
        "received_at": "2026-07-16T10:00:00Z",
        "source": "slack",
        "route": {"kind": "check"},
    }
    config.paths.inbox.mkdir(parents=True)
    (config.paths.inbox / "Ev1.json").write_text(json.dumps(raw_item))

    result = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    assert result.exit_code == 0
    (entry,) = json.loads(result.stdout)
    assert entry["item"] == {
        "id": "Ev1",
        "slack_user": "U1",
        "channel": "C1",
        "thread_ts": "1718000000.000200",
        "is_thread_reply": False,
        "raw_text": "do it",
        "received_at": "2026-07-16T10:00:00Z",
        "source": "slack",
        "mentioned": True,
    }


def test_inbox_drain_names_the_tied_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    FileInboxStore(config.paths.inbox).append(_item("Ev1"))
    FileThreadMap(config.paths.threads, SystemClock()).tie(
        _record("1718000000.000200").model_copy(update={"status": WorkerStatus.IDLE})
    )

    result = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    assert result.exit_code == 0
    (entry,) = json.loads(result.stdout)
    assert entry["tie"] == {
        "session": "pan-task",
        "terminal_address": "t12",
        "status": "idle",
        "note": (
            "this thread's work belongs to pan-task (idle); send follow-ups there; "
            "never start a second session for the same work"
        ),
    }


class _FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 7, 16, 10, 2, tzinfo=UTC)


def test_inbox_drain_json_emits_the_open_question(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    monkeypatch.setattr(wiring, "SystemClock", _FixedClock)
    FilePendingConfirmations(confirmations_path(config.paths.threads)).put(
        PendingConfirmation(
            conversation=Conversation.slack("1718000000.000200", "C1"),
            selector="pan docs",
            task="add the tests",
            requester="U1",
            candidates=[
                ConfirmationCandidate(address="t3", cwd=Path("/tmp/pan"), label="t3 (folder pan)")
            ],
            created_at=datetime(2026, 7, 16, 10, 0, tzinfo=UTC),
        )
    )
    FileInboxStore(config.paths.inbox).append(
        _item("Ev1").model_copy(
            update={"raw_text": "yes", "received_at": datetime(2026, 7, 16, 10, 1, tzinfo=UTC)}
        )
    )

    result = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    assert result.exit_code == 0
    (entry,) = json.loads(result.stdout)
    assert entry["open_question"] == {
        "selector": "pan docs",
        "task": "add the tests",
        "requester": "U1",
        "asked_at": "2026-07-16T10:00:00+00:00",
        "candidates": [{"number": 1, "label": "t3 (folder pan)", "address": "t3"}],
        "answered_by_requester": True,
        "answer_text": "yes",
    }


def test_inbox_drain_json_prints_the_item_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The orchestrator's skill parses this output: field names, order and formatting are a
    # contract, so the whole line is pinned.
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    FileInboxStore(config.paths.inbox).append(_item("Ev1"))

    result = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    assert result.exit_code == 0
    assert result.stdout == (
        '[{"item": {"id": "Ev1", "slack_user": "U1", "channel": "C1", '
        '"thread_ts": "1718000000.000200", "is_thread_reply": false, "raw_text": "do it", '
        '"received_at": "2026-07-16T10:00:00Z", "source": "slack", "mentioned": true}, '
        '"text": "do it", "tie": null, "open_question": null}]\n'
    )


@pytest.mark.parametrize(
    ("place", "expected_json_channel", "expected_first_line"),
    [
        ("C1", "C1", "Ev1 C1 1718000000.000200 U1"),
        (None, None, "Ev1 - 1718000000.000200 U1"),
    ],
    ids=["slack-channel", "no-place"],
)
def test_inbox_drain_shows_a_missing_place_as_a_dash_in_text_and_null_in_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    place: str | None,
    expected_json_channel: str | None,
    expected_first_line: str,
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    conversation = Conversation(source=ThreadSource.X, id="1718000000.000200", place=place)
    item = _item("Ev1").model_copy(update={"conversation": conversation})
    FileInboxStore(config.paths.inbox).append(item)
    json_result = runner.invoke(cli.app, ["inbox", "drain", "--json"])
    FileInboxStore(config.paths.inbox).append(item)

    text_result = runner.invoke(cli.app, ["inbox", "drain"])

    assert json.loads(json_result.stdout)[0]["item"]["channel"] == expected_json_channel
    assert text_result.stdout.splitlines()[0] == expected_first_line


@pytest.mark.parametrize("tied", [True, False], ids=["tied", "untied"])
def test_inbox_drain_text_adds_the_tie_line_only_for_a_tied_thread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tied: bool
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    FileInboxStore(config.paths.inbox).append(_item("Ev1"))
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.tie(_record("1718000000.000200"))
    if not tied:
        thread_map.untie(Conversation.slack("1718000000.000200"))

    result = runner.invoke(cli.app, ["inbox", "drain"])

    lines = result.stdout.splitlines()
    assert lines[:2] == ["Ev1 C1 1718000000.000200 U1", "  do it"]
    assert ("belongs to pan-task (spawning)" in result.stdout) is tied
    assert len(lines) == (3 if tied else 2)


def test_threads_get_prints_record_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    FileThreadMap(config.paths.threads, SystemClock()).put(_record("t-1"))

    result = runner.invoke(cli.app, ["threads", "get", "--thread", "t-1"])

    assert result.exit_code == 0
    record = json.loads(result.stdout)
    assert record["conversation"] == {"source": "slack", "id": "t-1", "place": "C1"}
    assert record["terminal_address"] == "t12"


def test_threads_get_unknown_prints_null(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)

    result = runner.invoke(cli.app, ["threads", "get", "--thread", "missing"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "null"


def test_spawn_wires_to_spawn_worker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    monkeypatch.setattr(
        wiring,
        "load_credentials",
        lambda path: SlackCredentials(
            bot_token=SecretStr(FAKE_BOT_TOKEN), app_token=SecretStr(FAKE_APP_TOKEN)
        ),
    )
    captured: dict[str, Any] = {}

    def fake_spawn_worker(**kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(cli, "spawn_worker", fake_spawn_worker)

    result = runner.invoke(
        cli.app,
        [
            "spawn",
            "--thread",
            "t-1",
            "--task",
            "build it",
            "--channel",
            "C1",
            "--stream",
            "backend",
            "--requester",
            "U0TEST",
            "--request-text",
            "build it, reply in slack",
        ],
    )

    assert result.exit_code == 0
    assert captured["origin"] == RequestOrigin(
        conversation=Conversation.slack("t-1", "C1"), requester="U0TEST"
    )
    assert captured["request_text"] == "build it, reply in slack"
    assert captured["reply_in_slack"] is False
    assert captured["task"] == "build it"
    assert captured["stream"] == "backend"
    assert "base" not in captured
    assert captured["app_space"] == "sp42"
    assert isinstance(captured["terminal_host"], ShellHcAdapter)


@pytest.mark.parametrize(
    ("default_repo", "repo_arguments", "expected_repo"),
    [
        (None, [], "cwd"),
        ("default", [], "default"),
        ("default", ["--repo", "named"], "named"),
        (None, ["--repo", "named"], "named"),
    ],
    ids=["no-default-uses-cwd", "default-repo", "repo-beats-default", "repo-without-default"],
)
def test_spawn_picks_the_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    default_repo: str | None,
    repo_arguments: list[str],
    expected_repo: str,
) -> None:
    # The desk runs in its own folder, not a repo: a request naming no repo starts in
    # orchestrator.default_repo when it is set, else in the folder pan was run from.
    config = _make_config(tmp_path)
    if default_repo is not None:
        config = config.model_copy(
            update={
                "orchestrator": config.orchestrator.model_copy(
                    update={"default_repo": tmp_path / default_repo}
                )
            }
        )
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    _use_slack(monkeypatch)
    run_folder = tmp_path / "cwd"
    run_folder.mkdir()
    monkeypatch.chdir(run_folder)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "spawn_worker", lambda **kwargs: captured.update(kwargs))
    resolved_arguments = [
        str(tmp_path / argument) if argument == "named" else argument for argument in repo_arguments
    ]

    result = runner.invoke(
        cli.app,
        [
            "spawn",
            "--thread",
            "t-1",
            "--channel",
            "C1",
            "--task",
            "build it",
            "--requester",
            "U0TEST",
            "--request-text",
            "build it",
            *resolved_arguments,
        ],
    )

    assert result.exit_code == 0
    assert captured["repo"].resolve() == (tmp_path / expected_repo).resolve()


@pytest.mark.parametrize(
    ("extra_arguments", "expected_from_thread_reply"),
    [([], False), (["--thread-reply"], True)],
    ids=["top-level", "thread-reply"],
)
def test_spawn_passes_thread_reply_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra_arguments: list[str],
    expected_from_thread_reply: bool,
) -> None:
    monkeypatch.setattr(wiring, "load_config", lambda: _make_config(tmp_path))
    monkeypatch.setattr(
        wiring,
        "load_credentials",
        lambda path: SlackCredentials(
            bot_token=SecretStr(FAKE_BOT_TOKEN), app_token=SecretStr(FAKE_APP_TOKEN)
        ),
    )
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "spawn_worker", lambda **kwargs: captured.update(kwargs))

    result = runner.invoke(
        cli.app,
        ["spawn", "--thread", "t-1", "--task", "build it", "--channel", "C1", *extra_arguments],
    )

    assert result.exit_code == 0
    assert captured["origin"].from_thread_reply is expected_from_thread_reply


def test_watcher_builds_from_config_and_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    terminal_host = _use_terminal_host(monkeypatch, _terminal_host_with())
    captured: dict[str, Any] = {}

    class FakeWatcher:
        def __init__(self, terminal_host: Any, orchestrator_terminal: str, inbox_dir: Path) -> None:
            captured["args"] = (terminal_host, orchestrator_terminal, inbox_dir)

        def start(self) -> None:
            captured["started"] = True

    monkeypatch.setattr(cli, "WatchdogInboxWatcher", FakeWatcher)

    result = runner.invoke(cli.app, ["watcher"])

    assert result.exit_code == 0
    # Built from config: the hc adapter, the orchestrator terminal name, the inbox dir.
    assert captured["args"] == (terminal_host, "pan-desk", config.paths.inbox)
    assert captured["started"] is True


def test_config_show_masks_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    monkeypatch.setattr(
        cli,
        "load_credentials",
        lambda path: SlackCredentials(
            bot_token=SecretStr(FAKE_BOT_TOKEN), app_token=SecretStr(FAKE_APP_TOKEN)
        ),
    )

    result = runner.invoke(cli.app, ["config", "show"])

    assert result.exit_code == 0
    assert FAKE_BOT_TOKEN not in result.stdout
    assert FAKE_APP_TOKEN not in result.stdout
    assert "**********" in result.stdout


def _use_terminal_host(
    monkeypatch: pytest.MonkeyPatch, terminal_host: FakeTerminalHost
) -> FakeTerminalHost:
    monkeypatch.setattr(wiring, "build_terminal_host", lambda kind: terminal_host)
    return terminal_host


def _use_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> PanConfig:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    # No test runs the real herdrmap: by default the map has no projects.
    _use_project_map(monkeypatch, FakeProjectMapSource())
    return config


def _use_project_map(
    monkeypatch: pytest.MonkeyPatch,
    project_map_source: FakeProjectMapSource | UnavailableProjectMapSource,
) -> None:
    monkeypatch.setattr(wiring, "HerdrmapProjectMapSource", lambda: project_map_source)


@pytest.mark.parametrize(
    "terminals, terminal_address, expected",
    [
        ([make_terminal("t12", agent_status=AgentStatus.BLOCKED)], "t12", "blocked"),
        ([make_terminal("t12", agent_status=AgentStatus.WORKING)], "t12", "running"),
        ([], "t12", "failed"),
        ([], "", "failed"),
    ],
    ids=["blocked", "working", "terminal-gone", "never-launched"],
)
def test_status_reads_the_recorded_terminal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    terminals: list[Any],
    terminal_address: str,
    expected: str,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    record = _record("t-1", terminal_address=terminal_address)
    record.status = WorkerStatus.RUNNING
    FileThreadMap(config.paths.threads, SystemClock()).put(record)
    terminal_host = FakeTerminalHost()
    for terminal in terminals:
        terminal_host.add(terminal)
    _use_terminal_host(monkeypatch, terminal_host)

    result = runner.invoke(cli.app, ["status", "--thread", "t-1"])

    assert result.exit_code == 0
    assert result.stdout.strip() == expected


def _summary(*, is_pan_owned: bool = True, drift: bool = False) -> SessionSummary:
    return SessionSummary(
        address="t12",
        name="pan-a" if is_pan_owned else None,
        where=None if is_pan_owned else "my-app / 1",
        cwd=Path("/tmp/worktree"),
        agent="claude-code",
        agent_status=AgentStatus.WORKING,
        thread_ts="t-1" if is_pan_owned else None,
        pan_status=WorkerStatus.RUNNING if is_pan_owned else None,
        is_pan_owned=is_pan_owned,
        drift=drift,
        role=SessionRole.STANDALONE,
    )


def test_sessions_json_emits_summary_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_config(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "collect_sessions",
        lambda terminal_host, thread_map, project_map_source: [_summary(drift=True)],
    )

    result = runner.invoke(cli.app, ["sessions", "--json"])

    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data[0]["address"] == "t12"
    assert data[0]["name"] == "pan-a"
    assert data[0]["agent_status"] == "working"
    assert data[0]["is_pan_owned"] is True
    assert data[0]["drift"] is True
    assert data[0]["thread_ts"] == "t-1"


def test_sessions_human_table_renders(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_config(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli,
        "collect_sessions",
        lambda terminal_host, thread_map, project_map_source: [
            _summary(drift=True),
            _summary(is_pan_owned=False),
        ],
    )

    result = runner.invoke(cli.app, ["sessions"])

    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0].split() == [
        "TERMINAL",
        "NAME",
        "AGENT",
        "OWNER",
        "PAN_STATUS",
        "DRIFT",
        "LAST_ASK",
    ]
    assert lines[1].split() == ["t12", "pan-a", "working", "pan", "running", "DRIFT"]
    assert "my-app / 1" in lines[2]
    assert "external" in lines[2]


def test_sessions_table_shows_the_inbox_thread_under_its_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    with_thread = _summary().model_copy(update={"inbox_thread_name": "pan-a: fix the build"})
    monkeypatch.setattr(
        cli,
        "collect_sessions",
        lambda terminal_host, thread_map, project_map_source: [
            with_thread,
            _summary(is_pan_owned=False),
        ],
    )

    result = runner.invoke(cli.app, ["sessions"])

    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[1].split()[:2] == ["t12", "pan-a"]
    assert lines[2].strip() == "inbox: pan-a: fix the build"
    assert "external" in lines[3]


def test_sessions_table_shows_the_session_name_and_topic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    named = _summary().model_copy(
        update={"session_name": "pan date-today stream", "topic": "date-today"}
    )
    monkeypatch.setattr(
        cli, "collect_sessions", lambda terminal_host, thread_map, project_map_source: [named]
    )

    result = runner.invoke(cli.app, ["sessions"])

    assert result.exit_code == 0
    assert result.stdout.splitlines()[2].strip() == (
        "session: pan date-today stream (topic date-today)"
    )


_RELAY_IN_THREAD = ["--thread", "1700000000.000100", "--channel", "C000TEST"]


def _live_terminal_host() -> FakeTerminalHost:
    terminal_host = FakeTerminalHost()
    terminal_host.add(make_terminal("t3", where="web / codex"))
    terminal_host.add(make_terminal("t4", where="web / review"))
    terminal_host.add(make_terminal("t5", name="pan-backend"))
    return terminal_host


def test_relay_echoes_resolved_name_and_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, "<@U000BOT> relay pan-backend re-run the failing test")
    terminal_host = _use_terminal_host(monkeypatch, _live_terminal_host())

    result = runner.invoke(
        cli.app,
        ["relay", "pan-backend", "re-run the failing test", *_RELAY_IN_THREAD, "--item", "Ev1"],
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == "relayed into pan-backend terminal t5"
    assert terminal_host.sent == [("t5", "re-run the failing test")]


@pytest.mark.parametrize(
    "typed, selector",
    [
        ("relay date-today re-run the failing test", "date-today"),
        ("relay pan date-today stream re-run the failing test", "pan date-today stream"),
    ],
    ids=["topic", "session-name"],
)
def test_relay_reaches_a_session_by_the_name_the_person_typed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, typed: str, selector: str
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, f"<@U000BOT> {typed}")
    FileThreadMap(config.paths.threads, SystemClock()).put(
        _record("1718000000.000300", terminal_address="t6").model_copy(
            update={
                "terminal_name": "pan-date-today-stream",
                "session_name": "pan date-today stream",
                "branch": "date-today",
            }
        )
    )
    terminal_host = _live_terminal_host()
    terminal_host.add(make_terminal("t6", name="pan-date-today-stream"))
    _use_terminal_host(monkeypatch, terminal_host)

    result = runner.invoke(
        cli.app,
        ["relay", selector, "re-run the failing test", *_RELAY_IN_THREAD, "--item", "Ev1"],
    )

    assert result.exit_code == 0
    assert result.stdout.strip() == "relayed into pan-date-today-stream terminal t6"
    assert terminal_host.sent == [("t6", "re-run the failing test")]


@pytest.mark.parametrize(
    "selector, terminal_host_errors, expected_error",
    [
        ("nope", {}, TargetNotFoundError),
        ("web", {}, TargetAmbiguousError),
        ("t5", {"send": TargetBlockedError("blocked")}, TargetBlockedError),
    ],
)
def test_relay_failures_propagate_typed_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    selector: str,
    terminal_host_errors: dict[str, Any],
    expected_error: type[PanError],
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, f"<@U000BOT> relay {selector} hi")
    terminal_host = _live_terminal_host()
    terminal_host.errors.update(terminal_host_errors)
    _use_terminal_host(monkeypatch, terminal_host)

    result = runner.invoke(cli.app, ["relay", selector, "hi", *_RELAY_IN_THREAD, "--item", "Ev1"])

    assert isinstance(result.exception, expected_error)
    assert terminal_host.sent == []


@pytest.mark.parametrize(
    "drained_texts, item_args, expected_error, item_unusable",
    [
        (["<@U000BOT> relay pan-backend hi"], [], None, False),
        (["<@U000BOT> relay pan-backend hi"], ["--item", "Ev9"], NoExactMatchError, True),
        (["<@U000BOT> relay pan-backen hi"], ["--item", "Ev1"], NoExactMatchError, False),
        (
            ["<@U000BOT> relay pan-backend hi", "<@U000BOT> actually, wait"],
            ["--item", "Ev1"],
            NoExactMatchError,
            True,
        ),
    ],
    ids=["no-item", "unknown-item", "typo", "not-the-newest"],
)
def test_relay_sends_only_to_a_session_the_person_named(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_texts: list[str],
    item_args: list[str],
    expected_error: type[PanError] | None,
    item_unusable: bool,
) -> None:
    expected_posts = [UNUSABLE_ITEM_REPLY] if item_unusable else []
    config = _use_config(monkeypatch, tmp_path)
    for index, text in enumerate(drained_texts, start=1):
        _drained(config, text, event_id=f"Ev{index}")
    terminal_host = _use_terminal_host(monkeypatch, _live_terminal_host())

    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, ["relay", "pan-backend", "hi", *_RELAY_IN_THREAD, *item_args])

    if expected_error is None:
        assert result.exit_code != 0
    else:
        assert isinstance(result.exception, expected_error)
    assert terminal_host.sent == []
    assert [text for _channel, _thread, text in slack.posts] == expected_posts


def test_read_recent_echoes_raw_history(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_config(monkeypatch, tmp_path)
    terminal_host = _use_terminal_host(monkeypatch, _live_terminal_host())

    result = runner.invoke(cli.app, ["read", "pan-backend"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "recent output"
    assert terminal_host.reads == [("t5", cli.READ_RECENT_LINES)]


@pytest.mark.parametrize(
    "recorded_name, expects_transcript",
    [("pan-backend", True), ("pan-task", False)],
    ids=["same-terminal", "address-reused-by-another-name"],
)
def test_read_full_echoes_the_transcript_only_of_the_same_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, recorded_name: str, expects_transcript: bool
) -> None:
    # hc can reuse an address for a terminal of another name; that record's transcript is
    # not this session's, so the screen history is read instead.
    config = _use_config(monkeypatch, tmp_path)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type": "assistant", "message": {"content": "all done"}}\n')
    record = _record("t-1", terminal_address="t5")
    record.terminal_name = recorded_name
    record.transcript_path = transcript
    FileThreadMap(config.paths.threads, SystemClock()).put(record)
    terminal_host = _use_terminal_host(monkeypatch, _live_terminal_host())

    result = runner.invoke(cli.app, ["read", "pan-backend", "--full"])

    assert result.exit_code == 0
    assert (result.stdout.strip() == "assistant: all done") is expects_transcript
    assert (terminal_host.reads == []) is expects_transcript


def test_read_not_found_propagates_target_not_found(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    terminal_host = _use_terminal_host(monkeypatch, _live_terminal_host())

    result = runner.invoke(cli.app, ["read", "nope"])

    assert isinstance(result.exception, TargetNotFoundError)
    assert terminal_host.reads == []


@pytest.mark.parametrize("terminal_address", ["t12", ""], ids=["recorded", "never-launched"])
def test_stop_removes_the_terminal_and_marks_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminal_address: str
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.put(_record("t-1", terminal_address=terminal_address))
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())

    result = runner.invoke(cli.app, ["stop", "--thread", "t-1"])

    assert result.exit_code == 0
    assert result.stdout == "stopped t-1\n"
    assert terminal_host.removed == ([terminal_address] if terminal_address else [])
    stopped = thread_map.get(Conversation.slack("t-1"))
    assert stopped is not None
    assert stopped.status is WorkerStatus.FAILED


def _x_record(post_id: str) -> ThreadRecord:
    return _record(post_id).model_copy(
        update={"conversation": Conversation(source=ThreadSource.X, id=post_id)}
    )


def test_stop_reaches_an_x_record_when_the_id_has_no_slack_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.put(_x_record("1800000000"))
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, ["stop", "--thread", "1800000000"])

    assert result.exit_code == 0
    assert terminal_host.removed == ["t12"]
    stopped = thread_map.get(Conversation(source=ThreadSource.X, id="1800000000"))
    assert stopped is not None
    assert stopped.status is WorkerStatus.FAILED
    assert slack.posts == []
    assert slack.markdown_posts == []


@pytest.mark.parametrize(
    ("stored_sources", "expected_source"),
    [
        ([ThreadSource.X], "x"),
        ([ThreadSource.X, ThreadSource.SLACK], "slack"),
    ],
    ids=["only-x", "slack-first"],
)
def test_thread_only_commands_fall_back_to_an_x_record_with_the_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stored_sources: list[ThreadSource],
    expected_source: str,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    for source in stored_sources:
        record = _x_record("1800000000") if source is ThreadSource.X else _record("1800000000")
        thread_map.put(record.model_copy(update={"status": WorkerStatus.RUNNING}))
    _use_terminal_host(monkeypatch, FakeTerminalHost())

    set_result = runner.invoke(
        cli.app, ["threads", "set", "--thread", "1800000000", "--status", "idle"]
    )
    get_result = runner.invoke(cli.app, ["threads", "get", "--thread", "1800000000"])
    status_result = runner.invoke(cli.app, ["status", "--thread", "1800000000"])

    assert set_result.exit_code == 0
    shown = json.loads(get_result.stdout)
    assert shown["conversation"]["source"] == expected_source
    assert shown["status"] == "idle"
    assert status_result.exit_code == 0
    other_statuses = [
        record.status
        for record in thread_map.records()
        if record.conversation.source.value != expected_source
    ]
    assert all(status is WorkerStatus.RUNNING for status in other_statuses)


def test_stop_edits_the_threads_status_message_to_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.put(
        _record("t-1", terminal_address="t12").model_copy(
            update={"status_message_ts": "1718000000.000900", "status_label": "fix the bug"}
        )
    )
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, ["stop", "--thread", "t-1"])

    assert result.exit_code == 0
    assert [(ts, text) for _channel, ts, _blocks, text in slack.status_updates] == [
        ("1718000000.000900", "Stopped: fix the bug")
    ]
    assert slack.posts == []
    assert slack.markdown_posts == []


def test_stop_never_stops_a_session_pan_did_not_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    desk_record = _record("t-1", terminal_address="t9").model_copy(
        update={"terminal_name": "desk-api", "started_by_pan": False, "status": WorkerStatus.IDLE}
    )
    thread_map.tie(desk_record)
    terminal_host = _use_terminal_host(
        monkeypatch, _terminal_host_with(make_terminal("t9", name="desk-api"))
    )

    result = runner.invoke(cli.app, ["stop", "--thread", "t-1"])

    assert isinstance(result.exception, NotPanSessionError)
    assert terminal_host.removed == []
    assert "t9" in terminal_host.terminals
    kept = thread_map.get(Conversation.slack("t-1"))
    assert kept is not None
    assert kept.tied is False
    assert kept.status is WorkerStatus.IDLE


def _terminal_host_with(*terminals: Any) -> FakeTerminalHost:
    terminal_host = FakeTerminalHost()
    for terminal in terminals:
        terminal_host.add(terminal)
    return terminal_host


@pytest.mark.parametrize(
    "error, expected_code",
    [
        (UnauthorizedSenderError("x"), 10),
        (ConfigMissingError("x"), 11),
        (CredentialsError("x"), 12),
        (InboxError("x"), 13),
        (ThreadNotFoundError("x"), 14),
        (SpawnError("x"), 15),
        (TerminalHostError("x"), 16),
        (HcError("x"), 16),
        (SlackPostError("x"), 17),
        (TargetNotFoundError("x"), 20),
        (TargetAmbiguousError("x", []), 21),
        (TerminalGoneError("x"), 22),
        (TargetBlockedError("x"), 23),
        (TerminalNameTakenError("x"), 24),
        (NotPanSessionError("x"), 25),
        (SessionBusyError("x"), 26),
        (ServiceError("x"), 27),
        (NoExactMatchError("x"), 28),
        (UnsavedWorkError("x"), 29),
        (GitWorktreeError("x"), 30),
        (UnsafeWorktreeError("x"), 31),
        (PrivateMessageError("x"), 32),
        (DiscardNotRequestedError("x"), 33),
        (UnansweredQuestionError("x"), 34),
        (XSourceRefusedError("x"), 35),
        (BriefUnavailableError("x"), 36),
        (ProjectMapUnavailableError("x"), 40),
        (TelegramPostError("x"), 44),
        (InterruptNotRequestedError("x"), 45),
        (PanError("x"), 1),
    ],
)
def test_main_exits_with_the_documented_code_for_each_error(
    monkeypatch: pytest.MonkeyPatch, error: PanError, expected_code: int
) -> None:
    def raise_error(**_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(cli, "app", raise_error)

    assert _main_exit_code(monkeypatch, []) == expected_code


def _main_exit_code(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> int | str | None:
    # Runs pan the way the installed binary does (`pan <arguments>`) and returns its exit code.
    monkeypatch.setattr(sys, "argv", ["pan", *arguments])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    return exit_info.value.code


def _tie_hook_record(config: PanConfig, worktree: Path) -> FileThreadMap:
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    record = _record("t-1", worktree_path=worktree).model_copy(
        update={"reply_mode": ReplyMode.SLACK}
    )
    thread_map.tie(record)
    return thread_map


@pytest.mark.parametrize(
    "command, payload_fields, expected_text, expected_status",
    [
        ("stop", {"hook_event_name": "Stop", "transcript_path": None}, "Finished", "idle"),
        (
            "notification",
            {
                "hook_event_name": "Notification",
                "notification_type": "permission_prompt",
                "message": "need input",
            },
            "Waiting for you",
            "blocked",
        ),
    ],
    ids=["stop-marks-idle", "notification-marks-blocked"],
)
def test_completion_hook_resolves_by_cwd_and_updates_the_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str,
    payload_fields: dict[str, Any],
    expected_text: str,
    expected_status: str,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    slack = _use_slack(monkeypatch)
    worktree = tmp_path / "wt" / "pan-a"
    thread_map = _tie_hook_record(config, worktree)
    payload = json.dumps({**payload_fields, "cwd": str(worktree)})

    result = runner.invoke(cli.app, ["hook", command], input=payload)

    assert result.exit_code == 0, result.output
    assert slack.posts == []
    assert slack.markdown_posts == []
    assert [(post.channel, post.thread_ts, post.text) for post in slack.status_posts] == [
        ("C1", "t-1", expected_text)
    ]
    recorded = thread_map.get(Conversation.slack("t-1"))
    assert recorded is not None
    assert recorded.status is WorkerStatus(expected_status)


@pytest.mark.parametrize(
    "raw_stdin",
    ['{"hook_event_name": "Stop", "cwd": "/wt/other", "transcript_path": null}', "not json"],
    ids=["cwd-matches-no-record", "unparseable-stdin"],
)
def test_hook_exits_cleanly_without_posting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_stdin: str
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    slack = _use_slack(monkeypatch)
    thread_map = _tie_hook_record(config, tmp_path / "wt" / "pan-a")
    tied = thread_map.get(Conversation.slack("t-1"))

    result = runner.invoke(cli.app, ["hook", "stop"], input=raw_stdin)

    assert result.exit_code == 0
    assert result.exception is None
    assert slack.posts == []
    assert slack.markdown_posts == []
    assert slack.status_posts == []
    assert thread_map.get(Conversation.slack("t-1")) == tied


def test_hook_subcommands_are_registered() -> None:
    result = runner.invoke(cli.app, ["hook", "--help"])

    assert result.exit_code == 0
    assert "stop" in result.stdout
    assert "notification" in result.stdout
    assert "session-start" in result.stdout
    assert "inbox-link" in result.stdout


def _inbox_link_payload(cwd: Path) -> str:
    result = {"thread_id": "thr_1", "url": "https://inbox.example/t/thr_1"}
    return json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "cwd": str(cwd),
            "tool_name": "mcp__plannotator__plannotator_inbox",
            "tool_input": {"action": "send_message", "body": "starting"},
            "tool_response": [{"type": "text", "text": json.dumps(result)}],
        }
    )


def test_hook_inbox_link_records_the_link_on_the_cwd_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    worktree = tmp_path / "wt" / "pan-task"
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.tie(_record("t-1", worktree_path=worktree))

    result = runner.invoke(cli.app, ["hook", "inbox-link"], input=_inbox_link_payload(worktree))

    assert result.exit_code == 0
    recorded = thread_map.get(Conversation.slack("t-1"))
    assert recorded is not None
    assert recorded.inbox_thread_id == "thr_1"
    assert recorded.inbox_thread_url == "https://inbox.example/t/thr_1"


@pytest.mark.parametrize(
    "raw_stdin, config_fails",
    [("not json", False), ('{"cwd": "/wt/unknown"}', False), ("{}", True)],
    ids=["unparseable", "no-record", "config-error"],
)
def test_hook_inbox_link_never_fails_the_tool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_stdin: str, config_fails: bool
) -> None:
    _use_config(monkeypatch, tmp_path)
    if config_fails:

        def missing_config() -> PanConfig:
            raise ConfigMissingError("no config")

        monkeypatch.setattr(wiring, "load_config", missing_config)

    result = runner.invoke(cli.app, ["hook", "inbox-link"], input=raw_stdin)

    assert result.exit_code == 0
    assert result.exception is None


def test_hook_inbox_link_records_the_link_from_the_real_inbox_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    worktree = tmp_path / "wt" / "pan-task"
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.tie(_record("t-1", worktree_path=worktree))
    result_json = json.dumps({"thread_id": "thr_1", "url": "https://inbox.example/t/thr_1"})
    text = f"Sent to the Plannotator Inbox (thread thr_1, https://inbox.example/t/thr_1).\n\n{result_json}"
    payload = json.dumps(
        {
            "hook_event_name": "PostToolUse",
            "cwd": f"{worktree}/",
            "tool_name": "mcp__plannotator__plannotator_inbox",
            "tool_input": {"action": "send_message", "body": "starting"},
            "tool_response": [{"type": "text", "text": text}],
        }
    )

    result = runner.invoke(cli.app, ["hook", "inbox-link"], input=payload)

    assert result.exit_code == 0
    recorded = thread_map.get(Conversation.slack("t-1"))
    assert recorded is not None
    assert recorded.inbox_thread_id == "thr_1"


@pytest.mark.parametrize(
    "raw_stdin, expected_line",
    [
        ("not json", "inbox-link hook: the payload carries no cwd"),
        ('{"cwd": "/wt/unknown"}', "inbox-link hook: no thread record for cwd=/wt/unknown"),
    ],
    ids=["no-cwd", "no-record"],
)
def test_hook_inbox_link_logs_why_it_recorded_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    raw_stdin: str,
    expected_line: str,
) -> None:
    _use_config(monkeypatch, tmp_path)
    cli.logger.addHandler(caplog.handler)
    try:
        result = runner.invoke(cli.app, ["hook", "inbox-link"], input=raw_stdin)
    finally:
        cli.logger.removeHandler(caplog.handler)

    assert result.exit_code == 0
    assert expected_line in caplog.messages


def test_hook_session_start_records_the_session_on_the_cwd_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.put(_record("t-1", worktree_path=tmp_path / "wt" / "pan-task"))
    payload = json.dumps(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(tmp_path / "wt" / "pan-task"),
            "session_id": "s-9",
            "transcript_path": "/home/.claude/projects/x/s-9.jsonl",
        }
    )

    result = runner.invoke(cli.app, ["hook", "session-start"], input=payload)

    assert result.exit_code == 0
    recorded = thread_map.get(Conversation.slack("t-1"))
    assert recorded is not None
    assert recorded.claude_session_id == "s-9"
    assert recorded.transcript_path == Path("/home/.claude/projects/x/s-9.jsonl")


def test_up_starts_the_orchestrator_from_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    FileThreadMap(config.paths.threads, SystemClock()).put(_record("t-1", terminal_address="t9"))
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())

    result = runner.invoke(cli.app, ["up"])

    assert result.exit_code == 0
    (run,) = terminal_host.runs
    assert run.name == "pan-desk"
    assert run.cwd == config.orchestrator.cwd
    assert run.argv[0] == "claude"
    assert run.parent is None
    assert result.stdout.splitlines() == [
        "orchestrator pan-desk started at t101",
        "marked 1 lost worker(s) failed: t-1",
    ]


@pytest.mark.parametrize(
    ("existing_text", "expected_written"),
    [(None, True), ("# a repo's own guide\n", False)],
    ids=["new-folder", "foreign-agents-file"],
)
def test_up_writes_the_desk_instructions_into_the_desk_folder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    existing_text: str | None,
    expected_written: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    agents_file = config.orchestrator.cwd / "AGENTS.md"
    if existing_text is not None:
        config.orchestrator.cwd.mkdir()
        agents_file.write_text(existing_text)
    _use_terminal_host(monkeypatch, FakeTerminalHost())

    result = runner.invoke(cli.app, ["up"])

    assert result.exit_code == 0
    if expected_written:
        assert agents_file.read_text() == DESK_INSTRUCTIONS_PATH.read_text()
    else:
        assert agents_file.read_text() == existing_text
    assert ("desk instructions not written" in result.stdout) is not expected_written


def test_up_starts_the_desk_under_the_configured_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _make_config(tmp_path)
    config = config.model_copy(
        update={"orchestrator": config.orchestrator.model_copy(update={"parent": "home-base"})}
    )
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    _use_project_map(monkeypatch, FakeProjectMapSource())
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())
    terminal_host.add(make_terminal("t7", name="home-base", agent="claude-code"))

    result = runner.invoke(cli.app, ["up"])

    assert result.exit_code == 0
    (run,) = terminal_host.runs
    assert run.name == "pan-desk"
    assert run.parent == "home-base"


@pytest.mark.parametrize(
    ("extra_arguments", "expected_reply_in_slack"),
    [([], False), (["--reply-in-slack"], True)],
    ids=["no-flag", "reply-in-slack"],
)
def test_reopen_wires_the_record_to_reopen_worker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra_arguments: list[str],
    expected_reply_in_slack: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    FileThreadMap(config.paths.threads, SystemClock()).put(_record("t-1"))
    monkeypatch.setattr(
        wiring,
        "load_credentials",
        lambda path: SlackCredentials(
            bot_token=SecretStr(FAKE_BOT_TOKEN), app_token=SecretStr(FAKE_APP_TOKEN)
        ),
    )
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "reopen_worker", lambda **kwargs: captured.update(kwargs))

    result = runner.invoke(
        cli.app, ["reopen", "--thread", "t-1", "--task", "one more thing", *extra_arguments]
    )

    assert result.exit_code == 0
    assert captured["record"].conversation == Conversation.slack("t-1", "C1")
    assert captured["task"] == "one more thing"
    assert captured["app_space"] == "sp42"
    assert captured["reply_in_slack"] is expected_reply_in_slack


def test_reopen_unknown_thread_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_config(monkeypatch, tmp_path)

    result = runner.invoke(cli.app, ["reopen", "--thread", "nope", "--task", "x"])

    assert isinstance(result.exception, ThreadNotFoundError)


def _assert_reports_to(reporter: Any, slack: RecordingSlack) -> None:
    # The reporter the command passed on posts through this Slack adapter.
    reporter.report(
        Conversation.slack("t-check", "C0CHECK"), ThreadNotice(reason=ThreadNoticeReason.NOT_SENT)
    )
    assert slack.posts[-1] == ("C0CHECK", "t-check", NOT_SENT_REPLY)


class _RecordingSlack(RecordingSlack):
    pass


def _use_slack(monkeypatch: pytest.MonkeyPatch) -> _RecordingSlack:
    slack = _RecordingSlack()
    monkeypatch.setattr(wiring, "build_slack_adapter", lambda config, clock: slack)
    return slack


def _threaded(
    name: str, agent_status: AgentStatus, thread_ts: str, minutes_ago: int = 0
) -> SessionSummary:
    return _summary().model_copy(
        update={
            "address": f"t-{name}",
            "name": name,
            "agent_status": agent_status,
            "thread_ts": thread_ts,
            "thread_channel": "C000TEST",
            "updated_at": datetime(2026, 7, 16, 10, 0, tzinfo=UTC) - timedelta(minutes=minutes_ago),
        }
    )


_SESSIONS_IN_THREAD = ["sessions", "--thread", "1700000000.000100", "--channel", "C000TEST"]


_SESSIONS_FOR_REQUESTER = [*_SESSIONS_IN_THREAD, "--requester", "U000TEST"]


@pytest.mark.parametrize(
    "show, expected_text",
    [
        (
            "t-pan-ocr,t-pan-docs",
            "*Your sessions*\n"
            "• *pan-ocr* · Waiting for you · <https://example.slack.com/p2|thread>\n"
            "• *pan-docs* · Idle",
        ),
        (
            "t-pan-docs, t-pan-ocr",
            "*Your sessions*\n"
            "• *pan-docs* · Idle\n"
            "• *pan-ocr* · Waiting for you · <https://example.slack.com/p2|thread>",
        ),
        (
            "t-pan-docs,t-pan-desk,t9",
            "*Your sessions*\n• *pan-docs* · Idle",
        ),
        ("t9", "None of those sessions is running."),
        ("", "None of those sessions is running."),
    ],
    ids=["given-order", "other-order", "orchestrator-and-unknown-dropped", "none-live", "empty"],
)
def test_sessions_show_sends_the_chosen_sessions_to_the_requester_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, show: str, expected_text: str
) -> None:
    _use_config(monkeypatch, tmp_path)
    summaries = [
        _threaded("pan-docs", AgentStatus.IDLE, "1700000000.000300"),
        _threaded("pan-ocr", AgentStatus.BLOCKED, "1700000000.000200"),
        _threaded("pan-desk", AgentStatus.BLOCKED, "1700000000.000400"),
    ]
    monkeypatch.setattr(
        cli, "collect_sessions", lambda terminal_host, thread_map, project_map_source: summaries
    )
    slack = _use_slack(monkeypatch)
    slack.permalinks["1700000000.000200"] = "https://example.slack.com/p2"

    result = runner.invoke(cli.app, [*_SESSIONS_FOR_REQUESTER, "--show", show])

    assert result.exit_code == 0
    assert result.stdout == ""
    assert slack.posts == []
    assert slack.markdown_posts == []
    assert slack.ephemerals == [("C000TEST", "1700000000.000100", "U000TEST", expected_text)]


def test_sessions_show_with_nothing_running_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli, "collect_sessions", lambda terminal_host, thread_map, project_map_source: []
    )
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, [*_SESSIONS_FOR_REQUESTER, "--show", ""])

    assert result.exit_code == 0
    assert slack.ephemerals == [
        ("C000TEST", "1700000000.000100", "U000TEST", "No sessions running.")
    ]


def test_sessions_posts_nothing_publicly_when_the_private_list_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli, "collect_sessions", lambda terminal_host, thread_map, project_map_source: [_summary()]
    )
    slack = _use_slack(monkeypatch)
    slack.ephemeral_error = SlackPostError("not delivered")

    result = runner.invoke(cli.app, [*_SESSIONS_FOR_REQUESTER, "--show", "t12"])

    assert isinstance(result.exception, PrivateMessageError)
    assert slack.posts == []
    assert slack.markdown_posts == []
    assert slack.ephemerals == []


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--show", "t12"],
        ["--requester", "U000TEST"],
        ["--thread", "1700000000.000100"],
        [*_SESSIONS_IN_THREAD[1:], "--show", "t12"],
        [*_SESSIONS_IN_THREAD[1:], "--requester", "U000TEST"],
        ["--match", "ocr"],
    ],
    ids=[
        "show-alone",
        "requester-alone",
        "thread-alone",
        "no-requester",
        "no-show",
        "retired-match",
    ],
)
def test_sessions_rejects_incomplete_slack_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra_args: list[str]
) -> None:
    _use_config(monkeypatch, tmp_path)
    monkeypatch.setattr(
        cli, "collect_sessions", lambda terminal_host, thread_map, project_map_source: [_summary()]
    )
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, ["sessions", *extra_args])

    assert result.exit_code != 0
    assert slack.posts == []
    assert slack.markdown_posts == []
    assert slack.ephemerals == []


class _CountingSlack(_RecordingSlack):
    def __init__(self) -> None:
        super().__init__()
        self.permalink_requests: list[tuple[str, str]] = []

    def permalink(self, channel: str, ts: str) -> str | None:
        self.permalink_requests.append((channel, ts))
        return super().permalink(channel, ts)


def test_sessions_fetches_links_only_for_the_sessions_shown_and_each_thread_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    summaries = [
        _threaded("pan-a", AgentStatus.BLOCKED, "1700000000.000200"),
        _threaded("pan-b", AgentStatus.WORKING, "1700000000.000200"),
        *[
            _threaded(f"pan-idle-{index}", AgentStatus.IDLE, f"1700000000.000{index}00", index)
            for index in range(3, 9)
        ],
    ]
    monkeypatch.setattr(
        cli, "collect_sessions", lambda terminal_host, thread_map, project_map_source: summaries
    )
    slack = _CountingSlack()
    monkeypatch.setattr(wiring, "build_slack_adapter", lambda config, clock: slack)

    show = ",".join(summary.address for summary in summaries)
    result = runner.invoke(cli.app, [*_SESSIONS_FOR_REQUESTER, "--show", show])

    assert result.exit_code == 0
    assert slack.permalink_requests == [
        ("C000TEST", "1700000000.000200"),
        ("C000TEST", "1700000000.000300"),
        ("C000TEST", "1700000000.000400"),
        ("C000TEST", "1700000000.000500"),
    ]


def test_check_command_posts_through_the_thread_map(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, ["check", "--thread", "t-1", "--channel", "C0TEST"])

    assert result.exit_code == 0
    assert slack.posts == [
        ("C0TEST", "t-1", "this thread isn't tied to a session; @pan sessions lists them")
    ]


def test_forget_command_unties_the_thread(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config = _use_config(monkeypatch, tmp_path)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.tie(_record("t-1"))
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, ["forget", "--thread", "t-1", "--channel", "C0TEST"])

    assert result.exit_code == 0
    record = thread_map.get(Conversation.slack("t-1"))
    assert record is not None
    assert record.tied is False
    assert slack.posts == [
        ("C0TEST", "t-1", "untied this thread from pan-task; the session was not stopped")
    ]


_GATE_THREAD = "1700000000.000100"


def _drained(
    config: PanConfig,
    raw_text: str,
    *,
    event_id: str = "Ev1",
    author: str = "U000TEST",
    thread_ts: str = _GATE_THREAD,
    channel: str = "C000TEST",
    source: ThreadSource = ThreadSource.SLACK,
) -> None:
    # Records the item as `pan inbox drain` would, so --item can find it.
    item = InboxItem(
        id=event_id,
        author=author,
        conversation=Conversation(source=source, id=thread_ts, place=channel),
        is_thread_reply=True,
        raw_text=raw_text,
        received_at=datetime.now(tz=UTC),
    )
    FileDrainedLog(drained_log_path(config.paths.threads)).record([item], datetime.now(tz=UTC))


def _tie_gate_thread(
    config: PanConfig, *, source: ThreadSource = ThreadSource.SLACK, **updates: object
) -> None:
    conversation = Conversation(source=source, id=_GATE_THREAD, place="C000TEST")
    FileThreadMap(config.paths.threads, SystemClock()).tie(
        _record(_GATE_THREAD).model_copy(
            update={"conversation": conversation, "requester": "U000TEST", **updates}
        )
    )


@pytest.mark.parametrize(
    "drained_text, discard_args, expected_discard",
    [
        (None, [], False),
        ("<@U000BOT> done --discard", ["--discard", "--item", "Ev1"], True),
        ("<@U000BOT> Done  \u2014discard", ["--discard", "--item", "Ev1"], True),
    ],
    ids=["keep", "discard-typed", "discard-phone-dash"],
)
def test_done_command_wires_to_done_thread(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_text: str | None,
    discard_args: list[str],
    expected_discard: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_gate_thread(config)
    if drained_text is not None:
        _drained(config, drained_text)
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    _use_slack(monkeypatch)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "done_thread", lambda **kwargs: captured.update(kwargs))

    result = runner.invoke(
        cli.app, ["done", "--thread", _GATE_THREAD, "--channel", "C000TEST", *discard_args]
    )

    assert result.exit_code == 0
    assert captured["conversation"] == Conversation.slack(_GATE_THREAD, "C000TEST")
    assert captured["discard"] is expected_discard
    assert captured["worktree_base"] == config.orchestrator.worktree_base
    assert captured["fallback_repo"] == config.orchestrator.cwd


@pytest.mark.parametrize(
    ("default_repo", "expected_fallback"),
    [(None, "pan"), ("default", "default")],
    ids=["no-default-uses-desk-folder", "default-repo"],
)
def test_done_command_falls_back_to_the_default_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    default_repo: str | None,
    expected_fallback: str,
) -> None:
    config = _make_config(tmp_path)
    if default_repo is not None:
        config = config.model_copy(
            update={
                "orchestrator": config.orchestrator.model_copy(
                    update={"default_repo": tmp_path / default_repo}
                )
            }
        )
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    _use_project_map(monkeypatch, FakeProjectMapSource())
    _tie_gate_thread(config)
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    _use_slack(monkeypatch)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "done_thread", lambda **kwargs: captured.update(kwargs))

    result = runner.invoke(cli.app, ["done", "--thread", _GATE_THREAD, "--channel", "C000TEST"])

    assert result.exit_code == 0
    assert captured["fallback_repo"] == tmp_path / expected_fallback


@pytest.mark.parametrize(
    "drained_text, drained_kwargs, item_args, later_text",
    [
        ("<@U000BOT> done --discard", {}, ["--item", "Ev9"], None),
        ("<@U000BOT> done --discard", {"channel": "C000OTHER"}, ["--item", "Ev1"], None),
        ("<@U000BOT> done --discard", {}, ["--item", "Ev1"], "<@U000BOT> wait, keep it"),
        ("<@U000BOT> done", {}, ["--item", "Ev1"], None),
    ],
    ids=["unknown-item", "other-channel", "not-the-newest", "plain-done"],
)
def test_done_command_refuses_discard_the_person_did_not_send(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_text: str,
    drained_kwargs: dict[str, Any],
    item_args: list[str],
    later_text: str | None,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_gate_thread(config)
    _drained(config, drained_text, **drained_kwargs)
    if later_text is not None:
        _drained(config, later_text, event_id="Ev2")
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    monkeypatch.setattr(cli, "done_thread", lambda **kwargs: pytest.fail("must not close"))

    exit_code = _main_exit_code(
        monkeypatch,
        ["done", "--thread", _GATE_THREAD, "--channel", "C000TEST", "--discard", *item_args],
    )

    assert exit_code == 33  # DiscardNotRequestedError
    assert terminal_host.removed == []
    # An unusable item gets a one-line reply; a message that is not `done --discard` gets none.
    unusable = asks_to_discard(drained_text)
    expected_posts = [UNUSABLE_ITEM_REPLY] if unusable else []
    assert [text for _channel, _thread, text in slack.posts] == expected_posts


def test_done_command_keeps_a_worktree_with_unsaved_work(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    worktree_path = config.orchestrator.worktree_base / "pan-task"
    worktree_path.mkdir(parents=True)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    thread_map.tie(_record("t-1", worktree_path=worktree_path))
    terminal_host = _use_terminal_host(
        monkeypatch, _terminal_host_with(make_terminal("t12", name="pan-task"))
    )
    git = FakeGitWorktree(
        status=WorktreeStatus(
            main_repo=tmp_path / "repo",
            is_main_worktree=False,
            branch="pan-task",
            modified_paths=["app.py"],
        ),
        branches={tmp_path / "repo": BranchStatus()},
    )
    monkeypatch.setattr(wiring, "ShellGitWorktreeAdapter", lambda: git)
    slack = _use_slack(monkeypatch)

    exit_code = _main_exit_code(monkeypatch, ["done", "--thread", "t-1", "--channel", "C0TEST"])

    assert exit_code == 29  # UnsavedWorkError
    assert terminal_host.removed == []
    assert slack.posts == [
        (
            "C0TEST",
            "t-1",
            "pan-task has 1 uncommitted file; kept it. "
            "Push or commit them, or send `@pan done --discard`.",
        )
    ]


def _send_to(selector: str, *extra_args: str) -> list[str]:
    return [
        "send",
        "--thread",
        _GATE_THREAD,
        "--channel",
        "C000TEST",
        "--to",
        selector,
        "--task",
        "add the tests",
        *extra_args,
    ]


_INTERRUPT = ["interrupt", "--thread", _GATE_THREAD, "--channel", "C000TEST"]
_FOLLOW_UP = ["send", "--thread", _GATE_THREAD, "--channel", "C000TEST", "--task", "more"]
_PROPOSE = [
    "propose",
    "--thread",
    _GATE_THREAD,
    "--channel",
    "C000TEST",
    "--to",
    "pan-7",
    "--task",
    "add the tests",
    "--requester",
    "U000TEST",
]


def test_send_command_wires_to_send_to_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, "<@U000BOT> to pan-7: add the tests")
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "send_to_session", lambda **kwargs: captured.update(kwargs))

    result = runner.invoke(
        cli.app,
        _send_to("pan-7", "--requester", "U000TEST", "--item", "Ev1", "--reply-in-slack"),
    )

    assert result.exit_code == 0
    assert captured["conversation"] == Conversation.slack(_GATE_THREAD, "C000TEST")
    assert captured["selector"] == "pan-7"
    assert captured["text"] == "add the tests"
    assert captured["requester"] == "U000TEST"
    assert captured["reply_in_slack"] is True
    assert captured["terminal_host"] is terminal_host
    _assert_reports_to(captured["reporter"], slack)


@pytest.mark.parametrize(
    "selector, drained_text, expected_sent",
    [
        ("pan-7", "<@U000BOT> to pan-7: add the tests", True),
        ("ocr", "<@U000BOT> to ocrr: rerun it", False),
    ],
    ids=["named", "typo"],
)
def test_send_command_sends_only_to_a_session_the_person_named(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    selector: str,
    drained_text: str,
    expected_sent: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, drained_text)
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    sent: list[str] = []
    monkeypatch.setattr(cli, "send_to_session", lambda **kwargs: sent.append(kwargs["selector"]))

    result = runner.invoke(cli.app, _send_to(selector, "--requester", "U000TEST", "--item", "Ev1"))

    assert sent == ([selector] if expected_sent else [])
    if not expected_sent:
        assert isinstance(result.exception, NoExactMatchError)
    assert slack.posts == []
    assert slack.markdown_posts == []


@pytest.mark.parametrize(
    "drained_kwargs, extra_args",
    [
        ({}, ["--item", "Ev9"]),
        ({"channel": "C000OTHER"}, ["--item", "Ev1"]),
        ({"author": "U000OTHER"}, ["--item", "Ev1", "--requester", "U000TEST"]),
        ({"later_text": "<@U000BOT> never mind"}, ["--item", "Ev1"]),
    ],
    ids=["unknown-item", "other-channel", "other-sender", "not-newest"],
)
def test_send_command_to_a_session_refuses_without_the_persons_recorded_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_kwargs: dict[str, Any],
    extra_args: list[str],
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    later_text = drained_kwargs.pop("later_text", None)
    _drained(config, "<@U000BOT> to pan-7: add the tests", **drained_kwargs)
    if later_text is not None:
        _drained(config, later_text, event_id="Ev2")
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    monkeypatch.setattr(cli, "send_to_session", lambda **kwargs: pytest.fail("must not send"))

    assert _main_exit_code(monkeypatch, _send_to("pan-7", *extra_args)) == 28  # NoExactMatchError


@pytest.mark.parametrize(
    "arguments, item_from_x, record_from_x",
    [
        (_send_to("pan-7", "--item", "Ev1"), True, False),
        (_send_to("pan-7", "--item", "Ev1"), False, True),
        (_FOLLOW_UP, False, True),
        ([*_FOLLOW_UP, "--item", "Ev1"], True, False),
        ([*_PROPOSE, "--item", "Ev1"], True, False),
        ([*_PROPOSE, "--item", "Ev1"], False, True),
        (["relay", "pan-7", "hi", *_RELAY_IN_THREAD, "--item", "Ev1"], True, False),
        (["relay", "pan-7", "hi", *_RELAY_IN_THREAD, "--item", "Ev1"], False, True),
        (["reopen", "--thread", _GATE_THREAD, "--task", "more"], False, True),
        (["reopen", "--thread", _GATE_THREAD, "--task", "more", "--item", "Ev1"], True, False),
        ([*_INTERRUPT, "--item", "Ev1"], True, False),
        ([*_INTERRUPT, "--item", "Ev1"], False, True),
    ],
    ids=[
        "send-to-item-from-x",
        "send-to-thread-from-x",
        "follow-up-thread-from-x",
        "follow-up-item-from-x",
        "propose-item-from-x",
        "propose-thread-from-x",
        "relay-item-from-x",
        "relay-thread-from-x",
        "reopen-thread-from-x",
        "reopen-item-from-x",
        "interrupt-item-from-x",
        "interrupt-thread-from-x",
    ],
)
def test_x_threads_never_reach_an_existing_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: list[str],
    item_from_x: bool,
    record_from_x: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    source = ThreadSource.X if item_from_x else ThreadSource.SLACK
    _drained(config, "<@U000BOT> to pan-7: add the tests", source=source)
    record_source = ThreadSource.X if record_from_x else ThreadSource.SLACK
    _tie_gate_thread(config, source=record_source)
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    for name in (
        "send_to_session",
        "follow_up_to_session",
        "propose_sessions",
        "relay_to_session",
        "reopen_worker",
        "interrupt_thread",
    ):
        monkeypatch.setattr(cli, name, lambda **kwargs: pytest.fail("must not reach a session"))

    result = runner.invoke(cli.app, arguments)

    assert isinstance(result.exception, XSourceRefusedError)
    assert str(result.exception) == (
        "messages from X cannot use to <name>: yet; they can only start new sessions"
    )
    assert slack.posts == []
    assert slack.markdown_posts == []


@pytest.mark.parametrize(
    ("extra_arguments", "expected_reply_in_slack"),
    [([], False), (["--reply-in-slack"], True)],
    ids=["no-flag", "reply-in-slack"],
)
def test_send_command_without_a_session_name_follows_up_to_the_tied_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extra_arguments: list[str],
    expected_reply_in_slack: bool,
) -> None:
    _use_config(monkeypatch, tmp_path)
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "follow_up_to_session", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(cli, "send_to_session", lambda **kwargs: pytest.fail("not a to-route"))

    result = runner.invoke(
        cli.app,
        [
            "send",
            "--thread",
            "t-1",
            "--channel",
            "C0TEST",
            "--task",
            "and the docs",
            *extra_arguments,
        ],
    )

    assert result.exit_code == 0
    assert captured["conversation"] == Conversation.slack("t-1", "C0TEST")
    assert captured["text"] == "and the docs"
    assert captured["terminal_host"] is terminal_host
    _assert_reports_to(captured["reporter"], slack)
    assert captured["reply_in_slack"] is expected_reply_in_slack


def _store_question(
    config: PanConfig, asked_minutes_ago: int, *, requester: str | None = "U1"
) -> None:
    FilePendingConfirmations(confirmations_path(config.paths.threads)).put(
        PendingConfirmation(
            conversation=Conversation.slack("1718000000.000200", "C1"),
            selector="pan docs",
            task="add the tests",
            requester=requester,
            candidates=[
                ConfirmationCandidate(address="t3", cwd=Path("/tmp/pan"), label="t3 (folder pan)")
            ],
            created_at=datetime.now(tz=UTC) - timedelta(minutes=asked_minutes_ago),
        )
    )


def _reply(event_id: str, author: str, raw_text: str = "yes") -> InboxItem:
    return _item(event_id).model_copy(
        update={"author": author, "raw_text": raw_text, "received_at": datetime.now(tz=UTC)}
    )


@pytest.mark.parametrize("mentioned", [True, False], ids=["mention", "untagged-reply"])
def test_inbox_drain_emits_whether_the_message_mentioned_pan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mentioned: bool
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    item = _item("Ev1").model_copy(update={"mentioned": mentioned})
    FileInboxStore(config.paths.inbox).append(item)

    result = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    (entry,) = json.loads(result.stdout)
    assert entry["item"]["mentioned"] is mentioned


@pytest.mark.parametrize(
    "author, expected_line",
    [
        ("U1", "  open question in this thread (answered by the requester)"),
        ("U000OTHER", "  open question in this thread (not answered by the requester)"),
    ],
    ids=["requester", "someone-else"],
)
def test_inbox_drain_text_says_whether_the_open_question_was_answered(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, author: str, expected_line: str
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _store_question(config, asked_minutes_ago=1)
    FileInboxStore(config.paths.inbox).append(_reply("Ev1", author))

    result = runner.invoke(cli.app, ["inbox", "drain"])

    assert result.exit_code == 0
    assert result.stdout.splitlines()[2:] == [expected_line]


@pytest.mark.parametrize(
    "drained_kwargs, item_args, later_text",
    [
        ({}, [], None),
        ({"author": "U000OTHER"}, ["--item", "Ev1"], None),
        ({}, ["--item", "Ev1"], "<@U000BOT> never mind"),
    ],
    ids=["no-item", "other-sender", "not-newest"],
)
def test_propose_command_refuses_without_the_requesters_newest_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_kwargs: dict[str, Any],
    item_args: list[str],
    later_text: str | None,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, "<@U000BOT> to pan docs: add the tests", **drained_kwargs)
    if later_text is not None:
        _drained(config, later_text, event_id="Ev2")
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    monkeypatch.setattr(cli, "propose_sessions", lambda **kwargs: pytest.fail("must not ask"))

    result = runner.invoke(cli.app, [*_PROPOSE, *item_args])

    assert result.exit_code != 0
    if item_args:
        assert isinstance(result.exception, NoExactMatchError)
    expected_posts = [UNUSABLE_ITEM_REPLY] if item_args else []
    assert [text for _channel, _thread, text in slack.posts] == expected_posts


@pytest.mark.parametrize(
    "arguments, stubbed, drained_text",
    [
        (
            _send_to("pan-7", "--item", "Ev1"),
            "send_to_session",
            "<@U000BOT> to pan-7: add the tests",
        ),
        ([*_PROPOSE, "--item", "Ev1"], "propose_sessions", "<@U000BOT> to pan docs: add the tests"),
        (
            ["relay", "pan-7", "hi", *_RELAY_IN_THREAD, "--item", "Ev1"],
            "relay_to_session",
            "<@U000BOT> relay pan-7 hi",
        ),
        (
            [
                "done",
                "--thread",
                _GATE_THREAD,
                "--channel",
                "C000TEST",
                "--discard",
                "--item",
                "Ev1",
            ],
            "done_thread",
            "<@U000BOT> done --discard",
        ),
    ],
    ids=["send-to", "propose", "relay", "done-discard"],
)
def test_a_later_message_from_someone_else_does_not_block_the_action(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: list[str],
    stubbed: str,
    drained_text: str,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_gate_thread(config)
    _drained(config, drained_text)
    _drained(config, "+1", event_id="Ev2", author="U000OTHER")
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(cli, stubbed, lambda *args, **kwargs: calls.append(stubbed))
    if stubbed == "relay_to_session":
        monkeypatch.setattr(
            cli, stubbed, lambda *args, **kwargs: calls.append(stubbed) or make_terminal("t7")
        )

    result = runner.invoke(cli.app, arguments)

    assert result.exit_code == 0, result.output
    assert calls == [stubbed]
    assert slack.posts == []
    assert slack.markdown_posts == []


def test_propose_command_wires_to_propose_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, "<@U000BOT> to pan docs: add the tests")
    terminal_host = _use_terminal_host(monkeypatch, FakeTerminalHost())
    slack = _use_slack(monkeypatch)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "propose_sessions", lambda **kwargs: captured.update(kwargs))

    result = runner.invoke(
        cli.app,
        [
            "propose",
            "--thread",
            _GATE_THREAD,
            "--channel",
            "C000TEST",
            "--to",
            "pan docs",
            "--task",
            "add the tests",
            "--candidate",
            "t3",
            "--candidate",
            "t4",
            "--requester",
            "U000TEST",
            "--item",
            "Ev1",
        ],
    )

    assert result.exit_code == 0
    assert captured["selector"] == "pan docs"
    assert captured["task"] == "add the tests"
    assert captured["candidate_addresses"] == ["t3", "t4"]
    assert captured["requester"] == "U000TEST"
    assert captured["reply_in_slack"] is False
    assert captured["terminal_host"] is terminal_host
    _assert_reports_to(captured["reporter"], slack)


@pytest.mark.parametrize(
    "arguments, expected_call, expected_choice",
    [
        (["--choice", "2"], "confirm_session", "2"),
        (["--choice", " Y "], "confirm_session", "yes"),
        (["--choice", "YES"], "confirm_session", "yes"),
        (["--cancel"], "cancel_confirmation", None),
    ],
    ids=["number", "y-with-spaces", "upper-case-yes", "cancel"],
)
def test_confirm_command_wires_the_reply(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: list[str],
    expected_call: str,
    expected_choice: str | None,
) -> None:
    _use_config(monkeypatch, tmp_path)
    _use_terminal_host(monkeypatch, FakeTerminalHost())
    _use_slack(monkeypatch)
    calls: list[tuple[str, dict[str, Any]]] = []
    for name in ("confirm_session", "cancel_confirmation"):
        monkeypatch.setattr(cli, name, lambda name=name, **kwargs: calls.append((name, kwargs)))

    result = runner.invoke(
        cli.app, ["confirm", "--thread", "t-1", "--channel", "C0TEST", *arguments]
    )

    assert result.exit_code == 0
    ((called, kwargs),) = calls
    assert called == expected_call
    assert kwargs["conversation"] == Conversation.slack("t-1", "C0TEST")
    assert kwargs.get("choice") == expected_choice


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--choice", "1", "--cancel"],
        ["--choice", "maybe"],
        ["--choice", "4"],
        ["--choice", "no"],
    ],
    ids=["neither", "both", "not-a-reply", "out-of-range", "no-is-cancel"],
)
def test_confirm_command_needs_exactly_one_of_choice_or_cancel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]
) -> None:
    _use_config(monkeypatch, tmp_path)

    result = runner.invoke(
        cli.app, ["confirm", "--thread", "t-1", "--channel", "C0TEST", *arguments]
    )

    assert result.exit_code != 0


@pytest.mark.parametrize(
    "answer_text, choice, expected_sent",
    [
        (None, "yes", False),
        ("yes", "yes", True),
        ("1", "1", True),
        ("yes please", "1", False),
        ("none of those", "yes", False),
        ("nope", "yes", False),
    ],
    ids=["unanswered", "yes", "number", "number-not-typed", "none-of-those", "nope"],
)
def test_confirm_command_sends_only_on_the_requesters_own_answer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    answer_text: str | None,
    choice: str,
    expected_sent: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _store_question(config, asked_minutes_ago=1)
    if answer_text is not None:
        FilePendingConfirmations(confirmations_path(config.paths.threads)).mark_answered(
            Conversation.slack("1718000000.000200"), datetime.now(tz=UTC), answer_text
        )
    terminal_host = _use_terminal_host(
        monkeypatch, _terminal_host_with(make_terminal("t3", cwd=Path("/tmp/pan")))
    )
    slack = _use_slack(monkeypatch)
    monkeypatch.setattr(wiring, "ShellPlannotatorInboxAdapter", FakeInboxDirectory)

    result = runner.invoke(
        cli.app,
        ["confirm", "--thread", "1718000000.000200", "--channel", "C1", "--choice", choice],
    )

    if expected_sent:
        assert result.exit_code == 0
        assert [address for address, _text in terminal_host.sent] == ["t3"]
    else:
        assert isinstance(result.exception, UnansweredQuestionError)
        assert terminal_host.sent == []
        assert slack.posts == []
        assert slack.markdown_posts == []


@pytest.fixture
def service_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeServiceManager:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(shutil, "which", lambda _name: "/opt/tools/bin/pan")
    manager = FakeServiceManager(home / "Library" / "LaunchAgents")
    monkeypatch.setattr(cli, "build_service_manager", lambda _home: manager)
    # No test reads the real config or credentials: by default there is no config, and the
    # default credentials file (in the test's folder) holds the Slack tokens.
    monkeypatch.setattr(wiring, "load_config", _no_config)
    default_credentials = tmp_path / "default-credentials.json"
    monkeypatch.setattr(cli, "DEFAULT_CREDENTIALS_PATH", default_credentials)
    save_credentials(
        SlackCredentials(bot_token=SecretStr("xoxb-fake"), app_token=SecretStr("xapp-fake")),
        default_credentials,
    )
    return manager


def _no_config() -> PanConfig:
    raise ConfigNotFoundError("no config")


def _invalid_config() -> PanConfig:
    raise ConfigMissingError("config file is not valid JSON")


@pytest.mark.parametrize(
    "slack_tokens, telegram_token, expected_lines, expected_removed",
    [
        (
            True,
            True,
            [
                "loaded com.pan.gateway",
                "loaded com.pan.telegram",
                "loaded com.pan.watcher",
                "loaded com.pan.up",
            ],
            [],
        ),
        (
            True,
            False,
            [
                "com.pan.telegram not installed: no Telegram token (pan config set-telegram-token)",
                "loaded com.pan.gateway",
                "loaded com.pan.watcher",
                "loaded com.pan.up",
            ],
            ["com.pan.telegram"],
        ),
        (
            False,
            True,
            [
                "com.pan.gateway not installed: no Slack tokens (pan config set-token)",
                "loaded com.pan.telegram",
                "loaded com.pan.watcher",
                "loaded com.pan.up",
            ],
            ["com.pan.gateway"],
        ),
        (
            False,
            False,
            [
                "com.pan.gateway not installed: no Slack tokens (pan config set-token)",
                "com.pan.telegram not installed: no Telegram token (pan config set-telegram-token)",
                "loaded com.pan.watcher",
                "loaded com.pan.up",
            ],
            ["com.pan.gateway", "com.pan.telegram"],
        ),
    ],
    ids=["both", "slack-only", "telegram-only", "neither"],
)
def test_service_install_installs_each_gateway_only_with_its_tokens(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    service_manager: FakeServiceManager,
    slack_tokens: bool,
    telegram_token: bool,
    expected_lines: list[str],
    expected_removed: list[str],
) -> None:
    config = _make_config(tmp_path).model_copy(
        update={"telegram": TelegramConfig(owner_user_id=1234)}
    )
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    if slack_tokens:
        save_credentials(
            SlackCredentials(bot_token=SecretStr("xoxb-fake"), app_token=SecretStr("xapp-fake")),
            config.paths.credentials,
        )
    if telegram_token:
        save_telegram_credentials(
            TelegramCredentials(bot_token=SecretStr("000000:fake-token")),
            config.paths.credentials,
        )
    # Agents left from an earlier install: one that is skipped now is removed.
    for label in ("com.pan.gateway", "com.pan.telegram"):
        service_manager.plists[label] = "<plist/>"
        service_manager.loaded[label] = LaunchdJobState(pid=412)

    result = runner.invoke(cli.app, ["service", "install"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[: len(expected_lines)] == expected_lines
    for label in expected_removed:
        assert label not in service_manager.plists
        assert label not in service_manager.loaded


def test_service_install_without_a_telegram_section_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, service_manager: FakeServiceManager
) -> None:
    config = _make_config(tmp_path)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    save_credentials(
        SlackCredentials(bot_token=SecretStr("xoxb-fake"), app_token=SecretStr("xapp-fake")),
        config.paths.credentials,
    )

    result = runner.invoke(cli.app, ["service", "install"])

    assert result.output.splitlines()[0] == (
        "com.pan.telegram not installed: no telegram section in the config"
    )


def test_service_install_with_an_invalid_config_fails_and_keeps_the_telegram_agent(
    monkeypatch: pytest.MonkeyPatch, service_manager: FakeServiceManager
) -> None:
    monkeypatch.setattr(wiring, "load_config", _invalid_config)
    service_manager.plists["com.pan.telegram"] = "<plist/>"
    service_manager.loaded["com.pan.telegram"] = LaunchdJobState(pid=412)

    assert _main_exit_code(monkeypatch, ["service", "install"]) == 11
    assert "com.pan.telegram" in service_manager.plists
    assert "com.pan.telegram" in service_manager.loaded
    assert ("write", "com.pan.gateway") not in service_manager.calls


def test_service_install_loads_every_agent_with_the_resolved_binary(
    service_manager: FakeServiceManager,
) -> None:
    result = runner.invoke(cli.app, ["service", "install"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[1:4] == [
        "loaded com.pan.gateway",
        "loaded com.pan.watcher",
        "loaded com.pan.up",
    ]
    assert "/opt/tools/bin/pan" in result.output
    assert "<string>/opt/tools/bin/pan</string>" in service_manager.plists["com.pan.gateway"]


def test_service_uninstall_reports_each_agent(service_manager: FakeServiceManager) -> None:
    service_manager.plists["com.pan.gateway"] = "<plist/>"
    service_manager.loaded["com.pan.gateway"] = LaunchdJobState(pid=412)

    result = runner.invoke(cli.app, ["service", "uninstall"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "com.pan.up: was not loaded, no plist",
        "com.pan.watcher: was not loaded, no plist",
        "com.pan.telegram: was not loaded, no plist",
        "com.pan.gateway: unloaded, plist deleted",
    ]


def test_service_status_lists_each_agent(service_manager: FakeServiceManager) -> None:
    service_manager.plists["com.pan.gateway"] = "<plist/>"
    service_manager.loaded["com.pan.gateway"] = LaunchdJobState(pid=412, last_exit_code=0)

    result = runner.invoke(cli.app, ["service", "status"])

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0].split() == ["com.pan.gateway", "installed", "loaded", "pid=412", "last_exit=0"]
    assert lines[1].split()[0] == "com.pan.telegram"
    assert lines[2].split() == [
        "com.pan.watcher",
        "not",
        "installed",
        "not",
        "loaded",
        "pid=-",
        "last_exit=-",
    ]


def test_service_install_failure_maps_to_service_exit_code(
    monkeypatch: pytest.MonkeyPatch, service_manager: FakeServiceManager
) -> None:
    service_manager.fail_bootstrap_for = "com.pan.gateway"
    assert _main_exit_code(monkeypatch, ["service", "install"]) == 27


def _use_project_host(monkeypatch: pytest.MonkeyPatch) -> FakeTerminalHost:
    # _project_host, with a project map that groups it into its two projects.
    _use_project_map(
        monkeypatch,
        FakeProjectMapSource(projects=[("atlas", ["t40", "t41"]), ("borealis", ["t50", "t51"])]),
    )
    return _use_terminal_host(monkeypatch, _project_host())


def _project_host() -> FakeTerminalHost:
    # The atlas project: orchestrator t40 with a stream t41; and borealis: t50 with t51.
    return _terminal_host_with(
        make_terminal("t40", name="atlas-orch", where="atlas / 1", cwd=Path("/tmp/a"), turn=2),
        make_terminal("t41", name="stream-login", parent="t40", cwd=Path("/tmp/a-login")),
        make_terminal("t50", name="borealis-orch", where="borealis / 1", cwd=Path("/tmp/b")),
        make_terminal("t51", name="stream-api", parent="t50", cwd=Path("/tmp/b-api")),
    )


_SEND_TO_PROJECT = [
    "send",
    "--thread",
    _GATE_THREAD,
    "--channel",
    "C000TEST",
    "--project",
    "atlas",
    "--task",
    "fix the login page",
    "--requester",
    "U000TEST",
    "--item",
    "Ev1",
]


@pytest.mark.parametrize(
    "drained_text, expected_exit, expected_sent",
    [
        ("<@U000BOT> atlas: fix the login page", 0, ["t40"]),
        ("<@U000BOT> atlass: fix the login page", 28, []),
    ],
    ids=["named-verbatim", "inexact"],
)
def test_send_to_project_sends_plainly_only_to_a_project_the_person_named(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_text: str,
    expected_exit: int,
    expected_sent: list[str],
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, drained_text)
    terminal_host = _use_project_host(monkeypatch)
    slack = _use_slack(monkeypatch)

    assert _main_exit_code(monkeypatch, _SEND_TO_PROJECT) == expected_exit

    assert [address for address, _text in terminal_host.sent] == expected_sent
    assert slack.status_posts == []
    # Nothing is tied: a later message in the thread starts fresh.
    assert FileThreadMap(config.paths.threads, SystemClock()).records() == []
    if expected_sent:
        (_address, typed) = terminal_host.sent[0]
        assert "pan " not in typed
        assert _GATE_THREAD not in typed
        assert slack.texts() == ["Sent to atlas-orch; it will answer in its own thread."]


def test_the_handoff_command_is_gone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _use_config(monkeypatch, tmp_path)

    result = runner.invoke(
        cli.app, ["handoff", "--thread", _GATE_THREAD, "--channel", "C000TEST", "--to", "t41"]
    )

    assert result.exit_code == 2


@pytest.mark.parametrize(
    "arguments",
    [
        [*_SEND_TO_PROJECT, "--to", "pan-7"],
        [*_PROPOSE, "--item", "Ev1", "--candidate", "t41", "--project-candidate", "t40"],
    ],
    ids=["send-to-and-project", "propose-both-kinds"],
)
def test_project_options_do_not_mix_with_session_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: list[str]
) -> None:
    _use_config(monkeypatch, tmp_path)
    terminal_host = _use_project_host(monkeypatch)

    result = runner.invoke(cli.app, arguments)

    assert result.exit_code != 0
    assert terminal_host.sent == []


def test_wiring_reads_the_project_map_from_herdrmap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []
    herdrmap_output = {
        "version": 3,
        "projects": [
            {
                "label": "atlas",
                "root": "t40",
                "sessions": [
                    {
                        "address": "t40",
                        "cwd": "/tmp/a",
                        "status": "idle",
                        "state": "live",
                        "role": "orchestrator",
                        "branch": "main",
                    }
                ],
            }
        ],
        "standalone": [],
        "other": [],
    }

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(herdrmap_output), "")

    monkeypatch.setattr(subprocess, "run", fake_run)

    project_map = wiring.Wiring(_make_config(tmp_path)).project_map_source.project_map([])

    assert commands[0][:3] == ["herdrmap", "map", "--json"]
    assert [(project.label, project.root) for project in project_map.projects] == [("atlas", "t40")]
    assert project_map.projects[0].sessions[0].branch == "main"


def test_send_to_project_without_herdrmap_exits_40_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drained(config, "<@U000BOT> atlas: fix the login page")
    terminal_host = _use_terminal_host(monkeypatch, _project_host())
    _use_project_map(monkeypatch, UnavailableProjectMapSource("herdrmap is not installed"))
    slack = _use_slack(monkeypatch)

    assert _main_exit_code(monkeypatch, _SEND_TO_PROJECT) == 40

    assert terminal_host.sent == []
    assert slack.status_posts == []
    assert (
        FileThreadMap(config.paths.threads, SystemClock()).get(Conversation.slack(_GATE_THREAD))
        is None
    )
    assert "herdrmap is not installed" in capsys.readouterr().err


def test_sessions_without_herdrmap_lists_every_session_standalone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path)
    _use_terminal_host(monkeypatch, _project_host())
    _use_project_map(monkeypatch, UnavailableProjectMapSource())

    result = runner.invoke(cli.app, ["sessions", "--json"])

    assert result.exit_code == 0
    listed = json.loads(result.stdout)
    assert [session["address"] for session in listed] == ["t40", "t41", "t50", "t51"]
    assert {(session["role"], session["project"]) for session in listed} == {("standalone", None)}


def test_interrupt_command_presses_the_stop_key_for_the_requesters_interrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_gate_thread(
        config,
        status=WorkerStatus.RUNNING,
        status_message_ts="1700000000.000900",
        status_label="fix the bug",
    )
    _drained(config, "interrupt")
    terminal_host = _use_terminal_host(
        monkeypatch,
        _terminal_host_with(
            make_terminal("t12", name="pan-task", agent_status=AgentStatus.WORKING)
        ),
    )
    slack = _use_slack(monkeypatch)

    exit_code = _main_exit_code(monkeypatch, [*_INTERRUPT, "--item", "Ev1"])

    assert exit_code == 0
    assert terminal_host.interrupted == ["t12"]
    assert terminal_host.removed == []
    assert [(ts, text) for _channel, ts, _blocks, text in slack.status_updates] == [
        ("1700000000.000900", "Finished: fix the bug")
    ]
    assert slack.texts() == ["Interrupted pan-task; the session is still open."]
    kept = FileThreadMap(config.paths.threads, SystemClock()).get(
        Conversation.slack(_GATE_THREAD, "C000TEST")
    )
    assert kept is not None
    assert (kept.tied, kept.status) == (True, WorkerStatus.IDLE)


@pytest.mark.parametrize(
    "drained_kwargs, item_args, later_text",
    [
        ({}, [], None),
        ({}, ["--item", "Ev9"], None),
        ({"author": "U000OTHER"}, ["--item", "Ev1"], None),
        ({"channel": "C000OTHER"}, ["--item", "Ev1"], None),
        ({}, ["--item", "Ev1"], "<@U000BOT> never mind"),
        ({"raw_text": "stop"}, ["--item", "Ev1"], None),
    ],
    ids=["no-item", "unknown-item", "not-the-requester", "other-channel", "not-newest", "stop"],
)
def test_interrupt_command_refuses_what_the_requester_did_not_send(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    drained_kwargs: dict[str, Any],
    item_args: list[str],
    later_text: str | None,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_gate_thread(config, status=WorkerStatus.RUNNING)
    raw_text = drained_kwargs.pop("raw_text", "interrupt")
    _drained(config, raw_text, **drained_kwargs)
    if later_text is not None:
        _drained(config, later_text, event_id="Ev2")
    terminal_host = _use_terminal_host(
        monkeypatch, _terminal_host_with(make_terminal("t12", name="pan-task"))
    )
    slack = _use_slack(monkeypatch)

    exit_code = _main_exit_code(monkeypatch, [*_INTERRUPT, *item_args])

    assert exit_code == 45  # InterruptNotRequestedError
    assert terminal_host.interrupted == []
    assert slack.texts() == ["Only the person who started this session can interrupt it."]
    assert slack.status_updates == []
