from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from terminal_host_fakes import FakeTerminalHost, make_terminal

from pan.backend.interface import (
    FULL_HISTORY_NOTICE,
    INCOMPLETE_READ_NOTICE,
    read_session,
    relay_to_session,
    resolve_target,
)
from pan.core.errors import TargetAmbiguousError, TargetBlockedError, TargetNotFoundError
from pan.core.models import Conversation, Terminal, TerminalRead, ThreadRecord

_NOW = datetime(2026, 7, 19, 10, 0, 0, tzinfo=UTC)


# Canned live set: two terminals in the same Herdr app space "web" (distinct tabs), one
# named terminal, and one whose tab label is unique. Exercises the precise-id precedence.
def _terminals() -> list[Terminal]:
    return [
        make_terminal("t3", where="web / codex"),
        make_terminal("t4", where="web / review"),
        make_terminal("t5", name="pan-backend"),
        make_terminal("t6", where="my-app / 1"),
    ]


def _record(address: str, transcript_path: Path | None) -> ThreadRecord:
    return ThreadRecord(
        conversation=Conversation.slack("t-1", "C1"),
        terminal_name="pan-backend",
        terminal_address=address,
        worktree_path=Path("/wt/pan-backend"),
        transcript_path=transcript_path,
        created_at=_NOW,
        updated_at=_NOW,
    )


@pytest.mark.parametrize(
    "selector, expected_address",
    [
        ("t4", "t4"),  # precise address
        ("pan-backend", "t5"),  # terminal name
        ("web / codex", "t3"),  # full Herdr app label
        ("my-app", "t6"),  # unique space label
    ],
)
def test_resolve_target_by_address_name_or_unique_label(
    selector: str, expected_address: str
) -> None:
    assert resolve_target(selector, _terminals()).address == expected_address


def test_resolve_target_zero_matches_raises_not_found() -> None:
    with pytest.raises(TargetNotFoundError):
        resolve_target("does-not-exist", _terminals())


def test_resolve_target_shared_space_raises_ambiguous_with_candidates() -> None:
    with pytest.raises(TargetAmbiguousError) as excinfo:
        resolve_target("web", _terminals())

    error = excinfo.value
    assert error.selector == "web"
    assert {candidate.address for candidate in error.candidates} == {"t3", "t4"}
    # The rendered message is the user-facing re-target payload (SKILL.md exit-21 route).
    rendered = str(error)
    assert "t3 (name=-, where=web / codex)" in rendered
    assert "t4 (name=-, where=web / review)" in rendered


def _named_record(address: str, terminal_name: str, session_name: str, branch: str) -> ThreadRecord:
    # A session pan started under the session naming convention.
    return ThreadRecord(
        conversation=Conversation.slack(f"t-{address}", "C1"),
        terminal_name=terminal_name,
        session_name=session_name,
        branch=branch,
        terminal_address=address,
        worktree_path=Path(f"/wt/{branch}"),
        created_at=_NOW,
        updated_at=_NOW,
    )


# Two repos' sessions on one topic, a numbered one, an old-style worker and a Herdr label
# that reads like a topic.
def _named_terminals() -> list[Terminal]:
    return [
        make_terminal("t10", name="pan-date-today-stream"),
        make_terminal("t11", name="jot-cli-date-today-stream"),
        make_terminal("t12", name="pan-date-today-2-stream"),
        make_terminal("t13", name="pan-login-stream"),
        make_terminal("t14", name="pan-1d317db2"),
        make_terminal("t15", where="review / 1"),
        make_terminal("t16", name="pan-review-stream"),
    ]


def _named_records() -> list[ThreadRecord]:
    return [
        _named_record("t10", "pan-date-today-stream", "pan date-today stream", "date-today"),
        _named_record(
            "t11", "jot-cli-date-today-stream", "jot-cli date-today stream", "date-today"
        ),
        _named_record("t12", "pan-date-today-2-stream", "pan date-today-2 stream", "date-today-2"),
        _named_record("t13", "pan-login-stream", "pan login stream", "login"),
        _named_record("t16", "pan-review-stream", "pan review stream", "review"),
        # A record from before session names: its hc name is its only name.
        ThreadRecord(
            conversation=Conversation.slack("t-old", "C1"),
            terminal_name="pan-1d317db2",
            terminal_address="t14",
            worktree_path=Path("/wt/pan-1d317db2"),
            created_at=_NOW,
            updated_at=_NOW,
        ),
    ]


@pytest.mark.parametrize(
    "selector, expected_address",
    [
        ("pan date-today stream", "t10"),
        ("jot-cli date-today stream", "t11"),
        ("pan-date-today-stream", "t10"),
        ("t11", "t11"),
        ("date-today-2", "t12"),
        ("pan date-today-2 stream", "t12"),
        ("login", "t13"),
        ("pan login stream", "t13"),
        ("pan-1d317db2", "t14"),
    ],
    ids=[
        "session-name",
        "other-repos-session-name",
        "hc-name",
        "address",
        "numbered-topic",
        "numbered-session-name",
        "unique-topic",
        "unique-session-name",
        "old-record-hc-name",
    ],
)
def test_resolve_target_by_session_name_or_topic(selector: str, expected_address: str) -> None:
    resolved = resolve_target(selector, _named_terminals(), _named_records())

    assert resolved.address == expected_address


@pytest.mark.parametrize(
    "selector, expected_candidates",
    [("date-today", {"t10", "t11"}), ("review", {"t15", "t16"})],
    ids=["topic-shared-across-repos", "topic-shared-with-a-herdr-label"],
)
def test_resolve_target_shared_topic_raises_ambiguous_with_candidates(
    selector: str, expected_candidates: set[str]
) -> None:
    with pytest.raises(TargetAmbiguousError) as excinfo:
        resolve_target(selector, _named_terminals(), _named_records())

    assert {candidate.address for candidate in excinfo.value.candidates} == expected_candidates


@pytest.mark.parametrize(
    "selector, records",
    [
        ("date", _named_records()),
        ("pan date-today", _named_records()),
        ("1d317db2", _named_records()),
        ("login", []),
        ("pan login stream", []),
    ],
    ids=[
        "part-of-a-topic",
        "part-of-a-session-name",
        "old-record-has-no-topic",
        "topic-without-records",
        "session-name-without-records",
    ],
)
def test_resolve_target_names_no_session_for_a_partial_or_unknown_name(
    selector: str, records: list[ThreadRecord]
) -> None:
    with pytest.raises(TargetNotFoundError):
        resolve_target(selector, _named_terminals(), records)


def test_relay_and_read_resolve_a_session_name() -> None:
    terminal_host = FakeTerminalHost()
    for terminal in _named_terminals():
        terminal_host.add(terminal)

    relayed = relay_to_session(
        terminal_host, "login", "rerun it", _named_terminals(), _named_records()
    )
    read = read_session(
        terminal_host,
        _named_records(),
        "pan login stream",
        _named_terminals(),
        full=False,
        lines=10,
        full_history_lines=100,
    )

    assert relayed.address == "t13"
    assert terminal_host.sent == [("t13", "rerun it")]
    assert terminal_host.reads == [("t13", 10)]
    assert read == "recent output"


@pytest.mark.parametrize("message", ["re-run the tests", "add the --json path"])
def test_relay_sends_verbatim_into_the_resolved_terminal(message: str) -> None:
    terminal_host = FakeTerminalHost()

    resolved = relay_to_session(terminal_host, "pan-backend", message, _terminals())

    assert resolved.address == "t5"
    assert terminal_host.sent == [("t5", message)]


@pytest.mark.parametrize("selector", ["does-not-exist", "web"])
def test_relay_does_not_send_when_target_unresolvable(selector: str) -> None:
    terminal_host = FakeTerminalHost()

    with pytest.raises((TargetNotFoundError, TargetAmbiguousError)):
        relay_to_session(terminal_host, selector, "hi", _terminals())

    assert terminal_host.timeline == []


def test_relay_into_a_blocked_target_raises_blocked() -> None:
    terminal_host = FakeTerminalHost(errors={"send": TargetBlockedError("blocked")})

    with pytest.raises(TargetBlockedError):
        relay_to_session(terminal_host, "t5", "yes", _terminals())


@pytest.mark.parametrize(
    "terminal_read, expected",
    [
        (TerminalRead(text="the recent text", complete=True), "the recent text"),
        (
            TerminalRead(text="just the screen", complete=False),
            f"{INCOMPLETE_READ_NOTICE}\njust the screen",
        ),
    ],
)
def test_read_recent_reads_history(terminal_read: TerminalRead, expected: str) -> None:
    terminal_host = FakeTerminalHost(read_result=terminal_read)

    content = read_session(
        terminal_host, [], "pan-backend", _terminals(), full=False, lines=42, full_history_lines=900
    )

    assert content == expected
    assert terminal_host.reads == [("t5", 42)]


def test_read_full_renders_the_recorded_transcript(tmp_path: Path) -> None:
    transcript = tmp_path / "s.jsonl"
    transcript.write_text('{"type": "user", "message": {"content": "fix it"}}\n')
    terminal_host = FakeTerminalHost()

    content = read_session(
        terminal_host,
        [_record("t5", transcript)],
        "pan-backend",
        _terminals(),
        full=True,
        lines=42,
        full_history_lines=900,
    )

    assert content == "user: fix it"
    assert terminal_host.reads == []


@pytest.mark.parametrize(
    "records",
    [[], [_record("t5", None)], [_record("t5", Path("/nonexistent/s.jsonl"))]],
    ids=["external", "no-transcript-recorded", "transcript-unreadable"],
)
def test_read_full_falls_back_to_labelled_screen_history(records: list[ThreadRecord]) -> None:
    terminal_host = FakeTerminalHost(read_result=TerminalRead(text="long history", complete=True))

    content = read_session(
        terminal_host,
        records,
        "pan-backend",
        _terminals(),
        full=True,
        lines=42,
        full_history_lines=900,
    )

    assert content == f"{FULL_HISTORY_NOTICE}\nlong history"
    assert terminal_host.reads == [("t5", 900)]


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize(
    "selector, expected_error",
    [("does-not-exist", TargetNotFoundError), ("web", TargetAmbiguousError)],
)
def test_read_does_not_touch_terminal_host_when_target_unresolvable(
    selector: str, expected_error: type[Exception], full: bool
) -> None:
    terminal_host = FakeTerminalHost()

    with pytest.raises(expected_error):
        read_session(
            terminal_host, [], selector, _terminals(), full=full, lines=10, full_history_lines=900
        )

    assert terminal_host.reads == []
