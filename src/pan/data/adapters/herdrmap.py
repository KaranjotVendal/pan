from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from pan.core.errors import ProjectMapUnavailableError
from pan.core.models import (
    AgentStatus,
    MappedProject,
    MappedSession,
    ProjectMap,
    SessionRole,
    Terminal,
    TerminalState,
)
from pan.utils.config import HERDRMAP_MAP_TIMEOUT_SECONDS
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_HERDRMAP = "herdrmap"
# Read-only. `--attention none` skips herdrmap's Inbox reads and `--no-extras` its plugin extras;
# pan reads neither, and together they take most of herdrmap's run time. Without `--all`, `other`
# is empty: pan counts a terminal the map does not list as in no project, which is what `other`
# would say.
_MAP_COMMAND: tuple[str, ...] = (_HERDRMAP, "map", "--json", "--attention", "none", "--no-extras")
# The `version` values pan knows: the keys it reads mean the same in all of them (version 4 only
# changed badges inside `extras`). herdrmap is alpha and bumps the version often, so a newer
# int is read anyway, with a warning; the map's own validation still refuses one whose keys
# pan needs are missing or changed.
LOWEST_HERDRMAP_VERSION = 1
NEWEST_KNOWN_HERDRMAP_VERSION = 4
# herdrmap writes its own failures to stderr as `herdrmap: <message>`; a usage error (Typer)
# comes as several lines inside a box drawn with Unicode box-drawing characters.
_STDERR_PREFIX = "herdrmap: "
_BOX_DRAWING_CHARACTERS = "".join(chr(code_point) for code_point in range(0x2500, 0x2580))
_BOX_EDGES = f"{_BOX_DRAWING_CHARACTERS} \t"
# A failure message is cut to this many characters, so the error stays one readable line.
FAILURE_MESSAGE_MAX_LENGTH = 300
HERDRMAP_INSTALL_HINT = "uv tool install git+https://github.com/KaranjotVendal/herdrmap"


# herdrmap could not give pan a map. Callers outside this adapter catch
# ProjectMapUnavailableError; the message says why, in one line.
class HerdrmapError(ProjectMapUnavailableError): ...


class _HerdrmapSession(BaseModel):
    # One session in herdrmap's JSON, as far as pan reads it. The other keys (place, machine,
    # inbox_thread, attention, extras, ...) are ignored. `status`, `state` and `role` stay
    # strings here: herdrmap may add values pan has no member for (`role` "view").
    address: str
    name: str | None = None
    cwd: str
    agent: str | None = None
    status: str | None = None
    state: str
    role: str
    parent: str | None = None
    depth: int = 0
    branch: str | None = None
    goal: str | None = None


class _HerdrmapProject(BaseModel):
    label: str
    root: str
    sessions: list[_HerdrmapSession]


class _HerdrmapMap(BaseModel):
    projects: list[_HerdrmapProject] = Field(default_factory=list)
    standalone: list[_HerdrmapSession] = Field(default_factory=list)
    other: list[_HerdrmapSession] = Field(default_factory=list)


def _agent_status(raw_status: str | None) -> AgentStatus:
    # herdrmap uses hc's status words; an unknown one absorbs to UNKNOWN, as in the hc adapter.
    if raw_status is None:
        return AgentStatus.NONE
    try:
        return AgentStatus(raw_status)
    except ValueError:
        return AgentStatus.UNKNOWN


def _session_role(session: _HerdrmapSession, project_root: str | None) -> SessionRole:
    # herdrmap's role, or, for a role pan has no member for, the one the session's place implies:
    # in a project, a stream when it has a parent and the orchestrator when it is the project's
    # root; anywhere else (or a parentless non-root in a project) standalone.
    try:
        return SessionRole(session.role)
    except ValueError:
        pass
    if project_root is None:
        role = SessionRole.STANDALONE
    elif session.parent is not None:
        role = SessionRole.STREAM
    elif session.address == project_root:
        role = SessionRole.ORCHESTRATOR
    else:
        role = SessionRole.STANDALONE
    logger.debug(
        f"herdrmap role {session.role!r} unknown, read as {role.value} address={session.address}"
    )
    return role


def _mapped_session(session: _HerdrmapSession, project_root: str | None = None) -> MappedSession:
    return MappedSession(
        address=session.address,
        name=session.name,
        cwd=Path(session.cwd),
        agent=session.agent,
        status=_agent_status(session.status),
        state=TerminalState.LIVE if session.state == "live" else TerminalState.FINISHED,
        role=_session_role(session, project_root),
        parent=session.parent,
        depth=session.depth,
        branch=session.branch,
        goal=session.goal,
    )


def project_map_from_json(output: str) -> ProjectMap:
    # herdrmap's `map --json` output as pan's ProjectMap. Raises HerdrmapError, never anything
    # else, for output that is not JSON, an unsupported `version`, or a map whose shape pan
    # cannot read.
    try:
        parsed: Any = json.loads(output)
    except (ValueError, RecursionError) as error:
        raise HerdrmapError("herdrmap map printed output that is not JSON") from error
    if not isinstance(parsed, dict):
        raise HerdrmapError("herdrmap map printed JSON that is not an object")
    version = parsed.get("version")
    # Checked as an int first: a bool is an int in Python, and a list or an object cannot be
    # compared with one.
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version < LOWEST_HERDRMAP_VERSION
    ):
        raise HerdrmapError(
            f"herdrmap map printed version {version!r}; pan reads version "
            f"{LOWEST_HERDRMAP_VERSION} or newer"
        )
    if version > NEWEST_KNOWN_HERDRMAP_VERSION:
        logger.warning(
            f"herdrmap map printed version {version}, newer than pan knows "
            f"({NEWEST_KNOWN_HERDRMAP_VERSION}); reading it anyway"
        )
    try:
        herdrmap_map = _HerdrmapMap.model_validate(parsed)
        return ProjectMap(
            projects=[
                MappedProject(
                    label=project.label,
                    root=project.root,
                    sessions=[
                        _mapped_session(session, project.root) for session in project.sessions
                    ],
                )
                for project in herdrmap_map.projects
            ],
            standalone=[_mapped_session(session) for session in herdrmap_map.standalone],
            other=[_mapped_session(session) for session in herdrmap_map.other],
        )
    except ValidationError as error:
        raise HerdrmapError(
            f"herdrmap map printed a version {version} map pan cannot read "
            f"({error.error_count()} problems)"
        ) from error


def _failure_message(completed: subprocess.CompletedProcess[str]) -> str:
    # herdrmap's own words for a failed run: the `error` of a `{"version": N, "error": ...}`
    # object on stdout when it printed one, else the text of its stderr lines, joined, with any
    # box drawn around them removed, cut to FAILURE_MESSAGE_MAX_LENGTH.
    try:
        parsed: Any = json.loads(completed.stdout)
    except ValueError, RecursionError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), str) and parsed["error"]:
        message = parsed["error"]
    else:
        text_lines = [
            line.strip(_BOX_EDGES).removeprefix(_STDERR_PREFIX)
            for line in completed.stderr.splitlines()
        ]
        message = " ".join(line for line in text_lines if line) or "no message"
    if len(message) <= FAILURE_MESSAGE_MAX_LENGTH:
        return message
    return message[: FAILURE_MESSAGE_MAX_LENGTH - 3].rstrip() + "..."


class HerdrmapProjectMapSource:
    # The ProjectMapSource behind every pan command: runs `herdrmap map --json` and reads its
    # map. herdrmap reads the terminal host itself (it also names the agent from the program in
    # each terminal's foreground, which is more accurate than hc's agent field), so the
    # `terminals` the caller passes are not used; pan trusts herdrmap's roles and sessions.
    # Every failure (not installed, a timeout, a non-zero exit, output pan cannot read) is
    # logged once at WARNING and raised as HerdrmapError.
    def __init__(self, timeout_seconds: float = HERDRMAP_MAP_TIMEOUT_SECONDS) -> None:
        self._timeout_seconds = timeout_seconds

    def project_map(self, terminals: list[Terminal]) -> ProjectMap:
        try:
            project_map = project_map_from_json(self._run_map())
        except HerdrmapError as error:
            logger.warning(f"herdrmap is unavailable, so pan sees no projects: {error}")
            raise
        logger.debug(
            f"herdrmap map read projects={len(project_map.projects)} "
            f"standalone={len(project_map.standalone)}"
        )
        return project_map

    def _run_map(self) -> str:
        try:
            completed = subprocess.run(
                list(_MAP_COMMAND),
                capture_output=True,
                text=True,
                check=False,
                timeout=self._timeout_seconds,
            )
        except FileNotFoundError as error:
            raise HerdrmapError(
                f"herdrmap is not installed (install it with `{HERDRMAP_INSTALL_HINT}`)"
            ) from error
        except subprocess.TimeoutExpired as error:
            raise HerdrmapError(
                f"herdrmap map did not answer within {self._timeout_seconds:g} seconds"
            ) from error
        except OSError as error:
            raise HerdrmapError(f"herdrmap could not be run ({type(error).__name__})") from error
        if completed.returncode != 0:
            raise HerdrmapError(
                f"herdrmap map failed (exit {completed.returncode}): {_failure_message(completed)}"
            )
        return completed.stdout
