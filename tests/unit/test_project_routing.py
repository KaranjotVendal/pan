from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from inbox_fakes import FakeInboxDirectory
from project_map_fakes import FakeProjectMapSource, UnavailableProjectMapSource
from reporter_fakes import RecordingReporter
from terminal_host_fakes import FakeTerminalHost, make_terminal

from pan.backend.confirmations import (
    FilePendingConfirmations,
    confirm_session,
    propose_sessions,
)
from pan.backend.project_routing import send_to_project
from pan.core.errors import (
    NoExactMatchError,
    PanError,
    ProjectMapUnavailableError,
    SessionBusyError,
    TargetBlockedError,
)
from pan.core.events import (
    NotDelivered,
    NotDeliveredReason,
    QuestionAsked,
    SessionNotice,
    SessionNoticeReason,
)
from pan.core.models import (
    AgentStatus,
    Conversation,
    PendingConfirmation,
    Terminal,
    ThreadRecord,
    WorkerStatus,
)
from pan.data.threadmap import FileThreadMap

_NOW = datetime(2026, 11, 23, 10, 0, 0, tzinfo=UTC)
_THREAD = "1700000000.000100"
_CONVERSATION = Conversation.slack(_THREAD, "C0TEST")
_TASK = "fix the login page"
_SLACK_TEXT = (
    "From Slack, for the atlas project (a request the person confirmed; reply in your own "
    f"thread, nothing goes back to Slack):\n\n{_TASK}"
)
_SENT = SessionNotice(reason=SessionNoticeReason.SENT_TO_PROJECT, session_name="atlas-orch")


class FixedClock:
    def now(self) -> datetime:
        return _NOW


def _orchestrator(**updates: object) -> Terminal:
    terminal = make_terminal(
        "t40", name="atlas-orch", where="atlas / 1", cwd=Path("/tmp/atlas"), turn=3
    )
    return terminal.model_copy(update=updates)


# Two projects (atlas: t40 with streams t41 and t42; borealis: t50 with t51), as the map
# source reports them.
_PROJECTS = [("atlas", ["t40", "t41", "t42"]), ("borealis", ["t50", "t51"])]


def _map_source(*extra_projects: tuple[str, list[str]]) -> FakeProjectMapSource:
    return FakeProjectMapSource(projects=[*_PROJECTS, *extra_projects])


def _terminals(orchestrator: Terminal | None = None) -> list[Terminal]:
    # The two projects' sessions, a standalone session t60 and a plain shell t61.
    return [
        orchestrator if orchestrator is not None else _orchestrator(),
        make_terminal("t41", name="stream-login", parent="t40", cwd=Path("/tmp/atlas-login")),
        make_terminal("t42", name="stream-docs", parent="t40", cwd=Path("/tmp/atlas-docs")),
        make_terminal("t50", name="borealis-orch", where="borealis / 1", cwd=Path("/tmp/b")),
        make_terminal("t51", name="stream-api", parent="t50", cwd=Path("/tmp/b-api")),
        make_terminal("t60", name="solo", where="misc / 1", cwd=Path("/tmp/solo")),
        make_terminal(
            "t61",
            name="dev-shell",
            parent="t40",
            cwd=Path("/tmp/atlas"),
            agent="zsh",
            agent_status=AgentStatus.NONE,
        ),
    ]


def _host(terminals: list[Terminal]) -> FakeTerminalHost:
    terminal_host = FakeTerminalHost()
    for terminal in terminals:
        terminal_host.add(terminal)
    return terminal_host


def _thread_map(tmp_path: Path) -> FileThreadMap:
    return FileThreadMap(tmp_path / "threads.json", FixedClock())


def _send(
    terminal_host: FakeTerminalHost,
    reporter: RecordingReporter,
    selector: str = "atlas",
    *,
    conversation: Conversation = _CONVERSATION,
    project_map_source: FakeProjectMapSource | UnavailableProjectMapSource | None = None,
) -> Terminal:
    return send_to_project(
        conversation=conversation,
        selector=selector,
        text=_TASK,
        terminal_host=terminal_host,
        reporter=reporter,
        project_map_source=project_map_source or _map_source(),
    )


@pytest.mark.parametrize(
    "conversation, expected_text",
    [
        (_CONVERSATION, _SLACK_TEXT),
        (Conversation.telegram("100", 4242), _SLACK_TEXT.replace("Slack", "Telegram")),
    ],
    ids=["slack", "telegram"],
)
def test_send_to_project_types_the_task_plainly_once(
    conversation: Conversation, expected_text: str
) -> None:
    terminal_host = _host(_terminals())

    _send(terminal_host, RecordingReporter(), conversation=conversation)

    # A neutral header and the task: no pan command, no thread id, no link.
    assert terminal_host.sent == [("t40", expected_text)]


def test_send_to_project_says_where_it_went_and_nothing_else() -> None:
    reporter = RecordingReporter()

    orchestrator = _send(_host(_terminals()), reporter)

    assert orchestrator.address == "t40"
    assert reporter.events() == [_SENT]


@pytest.mark.parametrize(
    "selector", ["atlas", "ATLAS", "t40", "atlas-orch"], ids=["label", "case", "address", "name"]
)
def test_send_to_project_sends_to_a_project_named_exactly(selector: str) -> None:
    terminal_host = _host(_terminals())

    _send(terminal_host, RecordingReporter(), selector)

    assert [address for address, _text in terminal_host.sent] == ["t40"]


@pytest.mark.parametrize(
    "selector, extra_projects",
    [
        ("atlas-login", []),
        ("stream-login", []),
        ("t41", []),
        ("solo", []),
        ("atlas", [("atlas", ["t60"])]),
    ],
    ids=["not-a-project", "stream-name", "stream-address", "no-orchestrator", "shared-label"],
)
def test_send_to_project_sends_nothing_without_one_exact_project(
    selector: str, extra_projects: list[tuple[str, list[str]]]
) -> None:
    terminal_host = _host(_terminals())
    reporter = RecordingReporter()

    with pytest.raises(NoExactMatchError):
        _send(terminal_host, reporter, selector, project_map_source=_map_source(*extra_projects))

    assert terminal_host.sent == []
    assert reporter.events() == []


@pytest.mark.parametrize(
    "agent_status, error_type, reason",
    [
        (AgentStatus.WORKING, SessionBusyError, NotDeliveredReason.BUSY),
        (AgentStatus.BLOCKED, TargetBlockedError, NotDeliveredReason.WAITING_ON_PROMPT),
    ],
    ids=["busy", "waiting-on-prompt"],
)
def test_send_to_project_refuses_an_orchestrator_that_is_not_ready(
    agent_status: AgentStatus, error_type: type[PanError], reason: NotDeliveredReason
) -> None:
    terminal_host = _host(_terminals(_orchestrator(agent_status=agent_status)))
    reporter = RecordingReporter()

    with pytest.raises(error_type):
        _send(terminal_host, reporter)

    assert terminal_host.sent == []
    assert reporter.events() == [NotDelivered(reason=reason, session_name="atlas-orch")]


def test_send_to_project_without_a_project_map_refuses_and_sends_nothing() -> None:
    terminal_host = _host(_terminals())
    reporter = RecordingReporter()

    with pytest.raises(ProjectMapUnavailableError, match="herdrmap is not installed"):
        _send(
            terminal_host,
            reporter,
            project_map_source=UnavailableProjectMapSource("herdrmap is not installed"),
        )

    assert terminal_host.sent == []
    assert reporter.reports == []


def _propose_atlas(
    tmp_path: Path,
    terminal_host: FakeTerminalHost,
    reporter: RecordingReporter,
    project_map_source: FakeProjectMapSource | UnavailableProjectMapSource,
    project_addresses: list[str] | None = None,
) -> PendingConfirmation | None:
    return propose_sessions(
        conversation=_CONVERSATION,
        selector="atlass",
        task=_TASK,
        requester="U000TEST",
        reply_in_slack=False,
        candidate_addresses=[],
        project_addresses=project_addresses or ["t40"],
        terminal_host=terminal_host,
        confirmations=FilePendingConfirmations(tmp_path / "confirmations.json"),
        reporter=reporter,
        clock=FixedClock(),
        project_map_source=project_map_source,
    )


def _confirm_yes(
    tmp_path: Path,
    terminal_host: FakeTerminalHost,
    thread_map: FileThreadMap,
    reporter: RecordingReporter,
    project_map_source: FakeProjectMapSource | UnavailableProjectMapSource | None = None,
) -> ThreadRecord | None:
    confirmations = FilePendingConfirmations(tmp_path / "confirmations.json")
    confirmations.mark_answered(_CONVERSATION, _NOW, "yes")
    return confirm_session(
        conversation=_CONVERSATION,
        choice="yes",
        terminal_host=terminal_host,
        thread_map=thread_map,
        inbox_directory=FakeInboxDirectory(),
        confirmations=confirmations,
        reporter=reporter,
        clock=FixedClock(),
        project_map_source=project_map_source or _map_source(),
    )


def test_propose_a_project_then_confirm_sends_it_plainly_and_ties_nothing(
    tmp_path: Path,
) -> None:
    terminal_host = _host(_terminals())
    thread_map = _thread_map(tmp_path)
    reporter = RecordingReporter()

    pending = _propose_atlas(
        tmp_path, terminal_host, reporter, _map_source(), project_addresses=["t40", "t41"]
    )

    # A stream is not a project: only the orchestrator's address is kept.
    assert pending is not None
    assert [candidate.project for candidate in pending.candidates] == ["atlas"]
    assert reporter.events() == [QuestionAsked(candidate_labels=["the atlas project"])]
    assert terminal_host.sent == []

    confirmed = _confirm_yes(tmp_path, terminal_host, thread_map, reporter)

    assert confirmed is None
    assert terminal_host.sent == [("t40", _SLACK_TEXT)]
    assert reporter.events()[1:] == [_SENT]
    # The thread stays untied, so the next message starts fresh; the question is closed.
    assert thread_map.records() == []
    assert FilePendingConfirmations(tmp_path / "confirmations.json").get(_CONVERSATION) is None


def test_confirming_a_project_leaves_the_threads_tie_as_it_was(tmp_path: Path) -> None:
    terminal_host = _host(_terminals())
    thread_map = _thread_map(tmp_path)
    tied = ThreadRecord(
        conversation=_CONVERSATION,
        terminal_name="solo",
        terminal_address="t60",
        worktree_path=Path("/tmp/solo"),
        status=WorkerStatus.RUNNING,
        created_at=_NOW,
        updated_at=_NOW,
        started_by_pan=False,
    )
    thread_map.tie(tied)
    _propose_atlas(tmp_path, terminal_host, RecordingReporter(), _map_source())

    _confirm_yes(tmp_path, terminal_host, thread_map, RecordingReporter())

    assert thread_map.records() == [tied]


def test_confirming_a_busy_project_keeps_the_question_for_a_new_answer(tmp_path: Path) -> None:
    terminal_host = _host(_terminals(_orchestrator(agent_status=AgentStatus.WORKING)))
    reporter = RecordingReporter()
    _propose_atlas(tmp_path, terminal_host, RecordingReporter(), _map_source())

    with pytest.raises(SessionBusyError):
        _confirm_yes(tmp_path, terminal_host, _thread_map(tmp_path), reporter)

    assert terminal_host.sent == []
    assert reporter.events() == [
        NotDelivered(reason=NotDeliveredReason.BUSY, session_name="atlas-orch", retry_choice="yes")
    ]
    kept = FilePendingConfirmations(tmp_path / "confirmations.json").get(_CONVERSATION)
    assert kept is not None
    assert kept.answered_at is None


def test_proposing_without_a_project_map_asks_only_about_the_sessions(tmp_path: Path) -> None:
    terminal_host = _host(_terminals())
    reporter = RecordingReporter()

    pending = propose_sessions(
        conversation=_CONVERSATION,
        selector="atlas",
        task="fix the login page",
        requester="U000TEST",
        reply_in_slack=False,
        candidate_addresses=["t60"],
        project_addresses=["t40"],
        terminal_host=terminal_host,
        confirmations=FilePendingConfirmations(tmp_path / "confirmations.json"),
        reporter=reporter,
        clock=FixedClock(),
        project_map_source=UnavailableProjectMapSource(),
    )

    # No map means no projects: the proposed project is dropped, the session is still asked.
    assert pending is not None
    assert [(candidate.address, candidate.project) for candidate in pending.candidates] == [
        ("t60", None)
    ]
    assert terminal_host.sent == []


def test_proposing_only_projects_without_a_project_map_refuses(tmp_path: Path) -> None:
    terminal_host = _host(_terminals())
    reporter = RecordingReporter()

    with pytest.raises(ProjectMapUnavailableError):
        _propose_atlas(tmp_path, terminal_host, reporter, UnavailableProjectMapSource())

    # Not "no session matches": nothing is asked or stored, and nothing is typed.
    assert reporter.reports == []
    assert FilePendingConfirmations(tmp_path / "confirmations.json").get(_CONVERSATION) is None
    assert terminal_host.sent == []


def test_confirming_a_project_without_a_project_map_keeps_the_question(tmp_path: Path) -> None:
    terminal_host = _host(_terminals())
    thread_map = _thread_map(tmp_path)
    _propose_atlas(tmp_path, terminal_host, RecordingReporter(), _map_source())
    reporter = RecordingReporter()

    with pytest.raises(ProjectMapUnavailableError):
        _confirm_yes(tmp_path, terminal_host, thread_map, reporter, UnavailableProjectMapSource())

    assert terminal_host.sent == []
    assert thread_map.records() == []
    assert reporter.reports == []
    # The question and its answer stay, so the same confirm works once herdrmap does.
    kept = FilePendingConfirmations(tmp_path / "confirmations.json").get(_CONVERSATION)
    assert kept is not None
    assert kept.answer_text == "yes"
    assert [candidate.project for candidate in kept.candidates] == ["atlas"]
