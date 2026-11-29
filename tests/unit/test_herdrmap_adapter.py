from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pan.core.errors import ProjectMapUnavailableError
from pan.core.models import AgentStatus, SessionRole, TerminalState
from pan.data.adapters.herdrmap import HerdrmapError, HerdrmapProjectMapSource


def _session(address: str, **overrides: Any) -> dict[str, Any]:
    # Every key of a version 3 session, as `herdrmap map --json` prints it (values made up).
    session: dict[str, Any] = {
        "address": address,
        "name": None,
        "place": {"space": "acme-shop", "tab": "1"},
        "cwd": "/home/dev/acme-shop",
        "machine": None,
        "agent": "claude-code",
        "status": "idle",
        "state": "live",
        "role": "standalone",
        "parent": None,
        "depth": 0,
        "branch": "main",
        "goal": None,
        "inbox_thread": None,
        "inbox_folder": None,
        "attention": None,
        "needs_you": None,
        "view_of": None,
        "folder_problem": None,
        "extras": {},
    }
    session.update(overrides)
    return session


# The shape of a live `herdrmap map --json` run: one project (an orchestrator and a stream),
# two standalone sessions (one on another machine), and `other` empty without --all.
_VERSION_3_MAP: dict[str, Any] = {
    "version": 3,
    "projects": [
        {
            "label": "acme-shop",
            "root": "t7",
            "sessions": [
                _session("t7", name="acme-lead", role="orchestrator", status="working"),
                _session(
                    "t48",
                    name="stream-checkout",
                    cwd="/home/dev/acme-shop-checkout",
                    role="stream",
                    parent="t7",
                    depth=1,
                    branch="checkout-flow",
                    goal="Ship the one-page checkout.",
                    inbox_thread="msg_01EXAMPLE",
                    inbox_folder="/home/dev/acme-shop",
                    attention={"open_questions": 1, "actions": 0},
                    needs_you="open_question",
                    extras={"worktree": {"path": "/home/dev/acme-shop-checkout", "ahead": 3}},
                ),
            ],
        }
    ],
    "standalone": [
        _session("t3", agent="pi", status="none", branch=None, place=None),
        _session("build-box/t2", machine="build-box", cwd="/srv/notes", status="sleeping"),
    ],
    "other": [],
}


def _fake_run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    raises: BaseException | None = None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append({"command": command, **kwargs})
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_a_version_3_map_becomes_pans_project_map(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_run(monkeypatch, stdout=json.dumps(_VERSION_3_MAP))

    project_map = HerdrmapProjectMapSource().project_map([])

    (project,) = project_map.projects
    assert (project.label, project.root) == ("acme-shop", "t7")
    orchestrator, stream = project.sessions
    assert (orchestrator.address, orchestrator.role, orchestrator.status) == (
        "t7",
        SessionRole.ORCHESTRATOR,
        AgentStatus.WORKING,
    )
    assert stream.model_dump() == {
        "address": "t48",
        "name": "stream-checkout",
        "cwd": Path("/home/dev/acme-shop-checkout"),
        "agent": "claude-code",
        "status": AgentStatus.IDLE,
        "state": TerminalState.LIVE,
        "role": SessionRole.STREAM,
        "parent": "t7",
        "depth": 1,
        "branch": "checkout-flow",
        "goal": "Ship the one-page checkout.",
    }
    local, remote = project_map.standalone
    assert (local.address, local.agent, local.status, local.branch) == (
        "t3",
        "pi",
        AgentStatus.NONE,
        None,
    )
    # A status pan has no member for absorbs to UNKNOWN rather than failing the map.
    assert (remote.address, remote.status) == ("build-box/t2", AgentStatus.UNKNOWN)
    assert project_map.other == []
    assert calls[0]["command"] == [
        "herdrmap",
        "map",
        "--json",
        "--attention",
        "none",
        "--no-extras",
    ]
    # A run over many terminals takes several seconds; 5 timed out on every live run.
    assert calls[0]["timeout"] == 20.0


def _adapter_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


@pytest.fixture
def adapter_caplog(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    # propagate=False on this logger, so attach caplog's handler directly.
    adapter_logger = logging.getLogger("pan.data.adapters.herdrmap")
    adapter_logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="pan.data.adapters.herdrmap"):
            yield caplog
    finally:
        adapter_logger.removeHandler(caplog.handler)


@pytest.mark.parametrize(
    "version, expected_warnings",
    [
        (1, []),
        (2, []),
        (3, []),
        (4, []),
        (5, ["herdrmap map printed version 5, newer than pan knows (4); reading it anyway"]),
        (99, ["herdrmap map printed version 99, newer than pan knows (4); reading it anyway"]),
    ],
)
def test_known_versions_are_read_silently_and_newer_ones_with_a_warning(
    monkeypatch: pytest.MonkeyPatch,
    adapter_caplog: pytest.LogCaptureFixture,
    version: int,
    expected_warnings: list[str],
) -> None:
    _fake_run(monkeypatch, stdout=json.dumps({**_VERSION_3_MAP, "version": version}))

    project_map = HerdrmapProjectMapSource().project_map([])

    assert [session.address for session in project_map.agent_sessions()] == [
        "t7",
        "t48",
        "t3",
        "build-box/t2",
    ]
    assert _adapter_warnings(adapter_caplog) == expected_warnings


@pytest.mark.parametrize(
    "version", [0, -1, True, "4", [4]], ids=["zero", "negative", "bool", "text", "list"]
)
def test_a_version_below_1_or_not_an_int_is_refused(
    monkeypatch: pytest.MonkeyPatch, version: object
) -> None:
    _fake_run(monkeypatch, stdout=json.dumps({**_VERSION_3_MAP, "version": version}))

    with pytest.raises(HerdrmapError, match=re.escape(f"printed version {version!r}")):
        HerdrmapProjectMapSource().project_map([])


def test_a_newer_version_missing_pans_keys_is_refused(
    monkeypatch: pytest.MonkeyPatch, adapter_caplog: pytest.LogCaptureFixture
) -> None:
    _fake_run(monkeypatch, stdout=json.dumps({"version": 5, "projects": [{"label": "x"}]}))

    with pytest.raises(HerdrmapError, match="version 5 map pan cannot read"):
        HerdrmapProjectMapSource().project_map([])

    newer, unavailable = _adapter_warnings(adapter_caplog)
    assert "newer than pan knows" in newer
    assert "herdrmap is unavailable" in unavailable


def test_a_view_tab_is_not_in_the_map(monkeypatch: pytest.MonkeyPatch) -> None:
    # herdrmap lists view tabs only in `other`, and only with --all, which pan does not pass: a
    # view tab t9 the host lists is absent from the map, so it is in no project.
    _fake_run(monkeypatch, stdout=json.dumps(_VERSION_3_MAP))

    project_map = HerdrmapProjectMapSource().project_map([])

    assert project_map.session_at("t9") is None
    assert project_map.project_of("t9") is None


def _map_with_unknown_role(*, in_project: bool, address: str, parent: str | None) -> dict:
    unknown = _session(address, role="observer", parent=parent)
    if not in_project:
        return {**_VERSION_3_MAP, "standalone": [unknown]}
    project = {"label": "acme-shop", "root": "t7", "sessions": [unknown]}
    return {**_VERSION_3_MAP, "projects": [project]}


@pytest.mark.parametrize(
    "in_project, address, parent, expected_role",
    [
        (True, "t48", "t7", SessionRole.STREAM),
        (True, "t7", None, SessionRole.ORCHESTRATOR),
        (True, "t49", None, SessionRole.STANDALONE),
        (False, "t3", None, SessionRole.STANDALONE),
    ],
    ids=["project-with-parent", "project-root", "project-no-parent", "outside-a-project"],
)
def test_an_unknown_role_is_read_from_the_sessions_place(
    monkeypatch: pytest.MonkeyPatch,
    in_project: bool,
    address: str,
    parent: str | None,
    expected_role: SessionRole,
) -> None:
    output = _map_with_unknown_role(in_project=in_project, address=address, parent=parent)
    _fake_run(monkeypatch, stdout=json.dumps(output))

    project_map = HerdrmapProjectMapSource().project_map([])

    session = project_map.session_at(address)
    assert session is not None
    assert session.role is expected_role


def _with_project(**project_overrides: Any) -> str:
    project = {**_VERSION_3_MAP["projects"][0], **project_overrides}
    return json.dumps({**_VERSION_3_MAP, "projects": [project]})


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps({**_VERSION_3_MAP, "version": [3]}),
        json.dumps({**_VERSION_3_MAP, "version": {"major": 3}}),
        json.dumps({**_VERSION_3_MAP, "version": 3.0}),
        json.dumps({**_VERSION_3_MAP, "version": True}),
        json.dumps({**_VERSION_3_MAP, "projects": "acme-shop"}),
        json.dumps({**_VERSION_3_MAP, "projects": None}),
        json.dumps({**_VERSION_3_MAP, "projects": [["t7"]]}),
        json.dumps({**_VERSION_3_MAP, "standalone": {"t3": {}}}),
        _with_project(sessions=None),
        _with_project(sessions=[["t7", "t48"]]),
        _with_project(label=None),
        _with_project(sessions=[_session("t7", cwd=7)]),
        _with_project(sessions=[{**_session("t7"), "address": None}]),
        _with_project(sessions=[_session("t7", depth="deep")]),
        "[" * 100_000,
        "",
    ],
    ids=[
        "version-list",
        "version-object",
        "version-float",
        "version-bool",
        "projects-text",
        "projects-null",
        "project-a-list",
        "standalone-an-object",
        "sessions-null",
        "session-a-list",
        "label-null",
        "cwd-a-number",
        "address-null",
        "depth-text",
        "nested-too-deep",
        "empty",
    ],
)
def test_a_malformed_map_raises_herdrmap_error_only(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    _fake_run(monkeypatch, stdout=stdout)

    with pytest.raises(HerdrmapError):
        HerdrmapProjectMapSource().project_map([])


# A Typer usage error as herdrmap prints it on stderr: two plain lines, then a Rich box.
_USAGE_ERROR_STDERR = (
    "Usage: herdrmap map [OPTIONS]\n"
    "Try 'herdrmap map --help' for help.\n"
    "\u256d\u2500 Error \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256e\n"
    "\u2502 No such option: --attention          \u2502\n"
    "\u2570\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256f\n"
)


@pytest.mark.parametrize(
    "stderr, expected_message",
    [
        (
            _USAGE_ERROR_STDERR,
            "failed (exit 2): Usage: herdrmap map [OPTIONS] Try 'herdrmap map --help' for "
            "help. Error No such option: --attention",
        ),
        (
            "herdrmap: warning: hc was slow\nherdrmap: hc is not running\n",
            "failed (exit 2): warning: hc was slow hc is not running",
        ),
        ("\u2500\u2500\u2500\n  \n", "failed (exit 2): no message"),
        ("herdrmap: " + "x" * 400, "failed (exit 2): " + "x" * 297 + "..."),
    ],
    ids=["usage-error-box", "several-lines", "only-a-border", "too-long"],
)
def test_a_failure_message_keeps_the_text_of_every_stderr_line(
    monkeypatch: pytest.MonkeyPatch, stderr: str, expected_message: str
) -> None:
    _fake_run(monkeypatch, returncode=2, stderr=stderr)

    with pytest.raises(HerdrmapError) as raised:
        HerdrmapProjectMapSource().project_map([])

    assert str(raised.value) == f"herdrmap map {expected_message}"


@pytest.mark.parametrize(
    "run_result, expected_message",
    [
        ({"stdout": json.dumps({**_VERSION_3_MAP, "version": 0})}, "version 0"),
        ({"stdout": json.dumps({**_VERSION_3_MAP, "version": "3"})}, "version '3'"),
        ({"stdout": json.dumps({"projects": []})}, "version None"),
        ({"stdout": "herdrmap map: not json"}, "not JSON"),
        ({"stdout": "[]"}, "not an object"),
        ({"stdout": json.dumps({"version": 3, "projects": [{"label": "x"}]})}, "cannot read"),
        (
            {
                "returncode": 3,
                "stdout": json.dumps({"version": 3, "error": "hc ls timed out"}),
            },
            "failed (exit 3): hc ls timed out",
        ),
        (
            {"returncode": 3, "stderr": "herdrmap: hc is not running\n"},
            "failed (exit 3): hc is not running",
        ),
        ({"returncode": 1}, "failed (exit 1): no message"),
        (
            {"raises": subprocess.TimeoutExpired(["herdrmap"], 20.0)},
            "did not answer within 20 seconds",
        ),
        ({"raises": FileNotFoundError("herdrmap")}, "herdrmap is not installed"),
        ({"raises": PermissionError("herdrmap")}, "could not be run (PermissionError)"),
    ],
    ids=[
        "version-zero",
        "version-as-text",
        "no-version",
        "invalid-json",
        "not-an-object",
        "missing-keys",
        "exit-with-error-json",
        "exit-with-stderr-line",
        "exit-with-no-message",
        "timeout",
        "not-installed",
        "cannot-run",
    ],
)
def test_a_failure_raises_a_clear_error_and_logs_a_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    run_result: dict[str, Any],
    expected_message: str,
) -> None:
    _fake_run(monkeypatch, **run_result)
    # propagate=False on this logger, so attach caplog's handler directly.
    adapter_logger = logging.getLogger("pan.data.adapters.herdrmap")
    adapter_logger.addHandler(caplog.handler)
    try:
        with (
            caplog.at_level(logging.WARNING, logger="pan.data.adapters.herdrmap"),
            pytest.raises(HerdrmapError, match=re.escape(expected_message)) as raised,
        ):
            HerdrmapProjectMapSource().project_map([])
    finally:
        adapter_logger.removeHandler(caplog.handler)

    assert isinstance(raised.value, ProjectMapUnavailableError)
    (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert "herdrmap is unavailable" in warning.getMessage()
    assert expected_message in warning.getMessage()
