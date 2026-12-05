from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel

from pan.backend.orchestrating_skill import (
    SkillVersion,
    orchestrating_skill,
    orchestrator_boot_brief,
    wake_instruction,
)
from pan.core.errors import TerminalGoneError, TerminalHostError, TerminalNameTakenError
from pan.core.models import Terminal, TerminalState, WorkerStatus
from pan.core.seams import DeskInstructions, TerminalHost, ThreadMap
from pan.utils.config import CLAUDE_AGENT_NAMES, ORCHESTRATOR_ROLE, PAN_ROLE_LABEL
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# Records in these statuses expect a live worker terminal behind them.
_LIVE_STATUSES = frozenset(
    {WorkerStatus.SPAWNING, WorkerStatus.RUNNING, WorkerStatus.IDLE, WorkerStatus.BLOCKED}
)


class UpReport(BaseModel, frozen=True):
    orchestrator_address: str
    started: bool
    woke: bool
    lost_threads: list[str]
    # False when the desk folder kept an AGENTS.md pan did not write, or the write failed.
    desk_instructions_written: bool


def _find(terminal_host: TerminalHost, terminal: str) -> Terminal | None:
    try:
        return terminal_host.get(terminal)
    except TerminalGoneError:
        return None


def _live_parent(terminal_host: TerminalHost, parent: str | None) -> str | None:
    # The parent to start the desk under: the configured one when it is live, else None. A
    # gone, finished or unreadable parent never fails `pan up`; the desk starts on its own.
    if parent is None:
        return None
    try:
        found = terminal_host.get(parent)
    except TerminalHostError as error:
        logger.warning(
            f"desk parent not found, starting the desk with no parent: {type(error).__name__}"
        )
        return None
    if found.state is not TerminalState.LIVE:
        logger.warning("desk parent is not live, starting the desk with no parent")
        return None
    return parent


def _ensure_orchestrator(
    terminal_host: TerminalHost,
    terminal: str,
    cwd: Path,
    command: list[str],
    skill: SkillVersion,
    parent: str | None,
) -> tuple[Terminal, bool]:
    # Returns the orchestrator (pan desk) terminal and whether it was started now. A live
    # Claude session under the name is left alone, wherever it runs (no re-parenting); a
    # finished one is removed and replaced, under `parent` when that is live. A live
    # terminal under the name running anything else is the person's, so pan refuses to
    # touch it rather than killing it.
    existing = _find(terminal_host, terminal)
    if existing is not None and existing.state is TerminalState.LIVE:
        if existing.agent in CLAUDE_AGENT_NAMES:
            return existing, False
        raise TerminalNameTakenError(
            f"live terminal {existing.address} is named {terminal} but is not running Claude "
            "Code; stop it or set a different orchestrator.terminal"
        )
    if existing is not None:
        terminal_host.remove(existing.address)
    live_parent = _live_parent(terminal_host, parent)
    started = terminal_host.run(
        name=terminal,
        cwd=cwd,
        argv=[*command, orchestrator_boot_brief(skill, live_parent)],
        labels={PAN_ROLE_LABEL: ORCHESTRATOR_ROLE},
        parent=live_parent,
    )
    logger.info(f"orchestrator started terminal={started.address}")
    return started, True


def reconcile_lost_workers(terminal_host: TerminalHost, thread_map: ThreadMap) -> list[str]:
    # Mark FAILED every record that expects a live worker whose terminal is gone (killed,
    # crashed, or lost to a reboot: the host recovers no worker, since hc workers run
    # without --keep). A later follow-up in the thread reopens in the same worktree. Nothing
    # is posted to Slack here; reporting stuck states belongs to the planned heartbeat. This
    # only rewrites records: no terminal is ever stopped or removed, so a desk session whose
    # terminal is gone is just marked FAILED.
    lost: list[str] = []
    for record in thread_map.records():
        if record.status not in _LIVE_STATUSES:
            continue
        terminal = (
            _find(terminal_host, record.terminal_address) if record.terminal_address else None
        )
        if terminal is not None and terminal.state is TerminalState.LIVE:
            continue
        thread_map.update_status(
            record.conversation, WorkerStatus.FAILED, session_name=record.terminal_name
        )
        lost.append(record.conversation.id)
    if lost:
        logger.info(f"reconcile marked lost workers failed count={len(lost)}")
    return lost


def bring_up(
    terminal_host: TerminalHost,
    thread_map: ThreadMap,
    desk_instructions: DeskInstructions,
    *,
    terminal: str,
    cwd: Path,
    command: list[str],
    parent: str | None = None,
) -> UpReport:
    # Idempotent: write the desk's AGENTS.md into its folder, ensure the orchestrator runs,
    # reconcile workers lost while pan was down, and wake an already-running orchestrator once
    # so a backlog in the inbox is drained. The instructions are written on every run, so an
    # upgrade reaches the next desk started there; a failed write never stops `pan up`. The
    # skill is read once, before any side effect; an unreadable one gives no version and the
    # boot brief or wake asks the orchestrator to read the file again.
    skill = orchestrating_skill()
    desk_instructions_written = desk_instructions.install(cwd)
    orchestrator, started = _ensure_orchestrator(
        terminal_host, terminal, cwd, command, skill, parent
    )
    lost = reconcile_lost_workers(terminal_host, thread_map)
    woke = False
    if not started:
        try:
            terminal_host.send(orchestrator.address, wake_instruction(skill))
            woke = True
        except TerminalHostError as error:
            logger.warning(f"pan up could not wake orchestrator: {type(error).__name__}")
    return UpReport(
        orchestrator_address=orchestrator.address,
        started=started,
        woke=woke,
        lost_threads=lost,
        desk_instructions_written=desk_instructions_written,
    )
