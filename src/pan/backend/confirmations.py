from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from pan.backend.directive import is_decline, picks_number, says_yes
from pan.backend.project_routing import ThreadLinkLookup, hand_to_project
from pan.backend.session_control import send_to_session
from pan.backend.sessions import project_map_or_empty
from pan.core.errors import (
    NoExactMatchError,
    SessionBusyError,
    TargetBlockedError,
    TargetNotFoundError,
    UnansweredQuestionError,
)
from pan.core.events import (
    ChoiceUnclear,
    NoSessionMatches,
    QuestionAsked,
    SessionNotice,
    SessionNoticeReason,
    ThreadNotice,
    ThreadNoticeReason,
)
from pan.core.models import (
    ConfirmationCandidate,
    Conversation,
    PendingConfirmation,
    ProjectMap,
    Terminal,
    TerminalState,
    ThreadRecord,
)
from pan.core.seams import (
    Clock,
    InboxDirectory,
    PendingConfirmations,
    ProjectMapSource,
    Reporter,
    TerminalHost,
    ThreadMap,
)
from pan.utils.config import CONFIRMATION_MAX_CANDIDATES, CONFIRMATION_TIMEOUT
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# `pan confirm --choice`: `yes` (or `y`) picks the only proposed session, a number picks one.
CONFIRM_YES = "yes"
_YES_WORDS = frozenset({"yes", "y"})


def confirmations_path(threads_path: Path) -> Path:
    # Kept next to the thread map.
    return threads_path.with_name("confirmations.json")


class FilePendingConfirmations:
    def __init__(self, path: Path) -> None:
        self._path = path

    def _read_all(self) -> dict[str, PendingConfirmation]:
        # Never fatal, because `pan inbox drain` reads it: an unreadable or malformed file
        # counts as no questions, and a malformed entry is skipped (both are dropped on the
        # next write). Keys are rebuilt from each question's conversation, and a question in
        # the flat shape from before Conversation existed is rewritten in the new one.
        try:
            raw_store = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            logger.warning(f"confirmations unreadable, treating as none: {type(e).__name__}")
            return {}
        if not isinstance(raw_store, dict):
            logger.warning("confirmations file is not an object, treating as none")
            return {}
        pending_by_key: dict[str, PendingConfirmation] = {}
        for stored_key, raw_pending in raw_store.items():
            try:
                pending = PendingConfirmation.model_validate(raw_pending)
            except ValidationError:
                logger.warning(f"confirmations skipping unparseable entry key={stored_key}")
                continue
            pending_by_key[pending.conversation.key] = pending
        return pending_by_key

    def _write_all(self, pending_by_key: dict[str, PendingConfirmation]) -> None:
        payload = {key: pending.model_dump(mode="json") for key, pending in pending_by_key.items()}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._path.with_name(self._path.name + ".tmp")
        temp_path.write_text(json.dumps(payload))
        temp_path.replace(self._path)

    def get(self, conversation: Conversation) -> PendingConfirmation | None:
        return self._read_all().get(conversation.key)

    def all_pending(self) -> list[PendingConfirmation]:
        return list(self._read_all().values())

    def put(self, pending: PendingConfirmation) -> None:
        # Replaces the thread's question, and drops every question that had expired by the
        # time this one was asked, so the file stays small.
        oldest_live = pending.last_asked_at() - CONFIRMATION_TIMEOUT
        pending_by_key = {
            key: stored
            for key, stored in self._read_all().items()
            if stored.last_asked_at() > oldest_live
        }
        pending_by_key[pending.conversation.key] = pending
        self._write_all(pending_by_key)
        logger.info(f"confirmation stored conversation={pending.conversation.key}")

    def mark_answered(
        self, conversation: Conversation, answered_at: datetime, answer_text: str
    ) -> None:
        # The requester replied in the thread after the question; the latest reply wins, so a
        # change of mind ("yes" then "no wait") is what `pan confirm` sees. A no-op when there
        # is no question.
        self._set_answer(conversation, answered_at, answer_text)
        logger.info(f"confirmation answered conversation={conversation.key}")

    def clear_answer(self, conversation: Conversation, asked_at: datetime) -> None:
        # pan asked again at `asked_at`: an earlier reply no longer answers the question.
        self._set_answer(conversation, None, None, asked_at=asked_at)
        logger.info(f"confirmation answer cleared conversation={conversation.key}")

    def _set_answer(
        self,
        conversation: Conversation,
        answered_at: datetime | None,
        answer_text: str | None,
        *,
        asked_at: datetime | None = None,
    ) -> None:
        pending_by_key = self._read_all()
        key = conversation.key
        stored = pending_by_key.get(key)
        if stored is None:
            return
        update: dict[str, object] = {"answered_at": answered_at, "answer_text": answer_text}
        if asked_at is not None:
            update["asked_at"] = asked_at
        pending_by_key[key] = stored.model_copy(update=update)
        self._write_all(pending_by_key)

    def clear(self, conversation: Conversation) -> None:
        pending_by_key = self._read_all()
        if pending_by_key.pop(conversation.key, None) is not None:
            self._write_all(pending_by_key)
            logger.info(f"confirmation cleared conversation={conversation.key}")


def live_pending(pending: PendingConfirmation | None, now: datetime) -> PendingConfirmation | None:
    # The question, unless it has expired. Measured from when pan last asked, so asking again
    # keeps the question open longer.
    if pending is None or now - pending.last_asked_at() >= CONFIRMATION_TIMEOUT:
        return None
    return pending


def is_answer(pending: PendingConfirmation, author: str, received_at: datetime) -> bool:
    # A message answers the question when the requester sent it after pan last asked and
    # before the question expired. A question stored without a requester (before pan kept one)
    # is never answered: it expires.
    return (
        pending.requester is not None
        and author == pending.requester
        and pending.last_asked_at() < received_at
        and live_pending(pending, received_at) is not None
    )


def normalize_choice(choice: str) -> str | None:
    # `yes` for yes or y, the digit for a number from 1 to CONFIRMATION_MAX_CANDIDATES, any
    # case and surrounding spaces; None for anything else.
    cleaned = choice.strip().lower()
    if cleaned in _YES_WORDS:
        return CONFIRM_YES
    if cleaned.isdigit() and 1 <= int(cleaned) <= CONFIRMATION_MAX_CANDIDATES:
        return cleaned
    return None


def candidate_label(terminal: Terminal) -> str:
    # The session as `sessions` shows it: name, then Herdr label and folder.
    name = terminal.name or terminal.address
    details = [terminal.where, f"folder {terminal.cwd.name}" if terminal.cwd.name else None]
    shown = ", ".join(detail for detail in details if detail)
    return f"{name} ({shown})" if shown else name


def _live_terminals(terminal_host: TerminalHost) -> list[Terminal]:
    return [
        terminal
        for terminal in terminal_host.list_terminals()
        if terminal.state is TerminalState.LIVE
    ]


def project_candidate_label(project: str) -> str:
    return f"the {project} project"


def _valid_candidates(
    candidate_addresses: Sequence[str],
    project_addresses: Sequence[str],
    terminals: list[Terminal],
    project_map: ProjectMap | None,
) -> list[ConfirmationCandidate]:
    # The proposed addresses that are live terminals, in order, each once, at most
    # CONFIRMATION_MAX_CANDIDATES: sessions first, then projects, each named by its
    # orchestrator's address, which must still root a project in `project_map`. Any other
    # address is dropped with a log line.
    by_address = {terminal.address: terminal for terminal in terminals}
    candidates: list[ConfirmationCandidate] = []
    proposed = [(address, False) for address in candidate_addresses]
    proposed += [(address, True) for address in project_addresses]
    for address, is_project in proposed:
        terminal = by_address.get(address)
        if terminal is None:
            logger.warning(f"proposed session is not a live terminal address={address}")
            continue
        project = (
            project_map.project_rooted_at(address)
            if is_project and project_map is not None
            else None
        )
        if is_project and project is None:
            logger.warning(f"proposed project has no orchestrator at address={address}")
            continue
        if any(candidate.address == address for candidate in candidates):
            continue
        candidates.append(
            ConfirmationCandidate(
                address=address,
                name=terminal.name,
                cwd=terminal.cwd,
                where=terminal.where,
                label=project_candidate_label(project.label)
                if project is not None
                else candidate_label(terminal),
                project=project.label if project is not None else None,
            )
        )
    if len(candidates) > CONFIRMATION_MAX_CANDIDATES:
        logger.warning(
            f"proposal cut to {CONFIRMATION_MAX_CANDIDATES} of {len(candidates)} sessions"
        )
    return candidates[:CONFIRMATION_MAX_CANDIDATES]


def _project_map_for_proposal(
    project_map_source: ProjectMapSource,
    terminals: list[Terminal],
    candidate_addresses: Sequence[str],
) -> ProjectMap:
    if not candidate_addresses:
        return project_map_source.project_map(terminals)
    return project_map_or_empty(project_map_source, terminals)


def propose_sessions(
    *,
    conversation: Conversation,
    selector: str,
    task: str,
    requester: str | None,
    reply_in_slack: bool,
    candidate_addresses: Sequence[str],
    terminal_host: TerminalHost,
    confirmations: PendingConfirmations,
    reporter: Reporter,
    clock: Clock,
    project_map_source: ProjectMapSource,
    project_addresses: Sequence[str] = (),
) -> PendingConfirmation | None:
    # The orchestrator's guess for a named session or project with no exact match: store the
    # task and the proposed sessions (or projects, by their orchestrators' addresses) as the
    # thread's open question and ask the person to confirm. Nothing is typed into any session
    # here. Only live terminals count; with none, pan says no session matches, stores nothing
    # and clears any earlier question in the thread.
    terminals = _live_terminals(terminal_host)
    # The map is read only for proposed projects. When it cannot be read there are no projects:
    # with only projects proposed, ProjectMapUnavailableError goes up (exit 40) and nothing is
    # asked or cleared; with sessions proposed too, the projects are dropped and only the
    # sessions are asked about.
    project_map = (
        _project_map_for_proposal(project_map_source, terminals, candidate_addresses)
        if project_addresses
        else None
    )
    candidates = _valid_candidates(candidate_addresses, project_addresses, terminals, project_map)
    if not candidates:
        confirmations.clear(conversation)
        reporter.report(conversation, NoSessionMatches(selector=selector))
        logger.info(f"proposal found no session conversation={conversation.key}")
        return None
    pending = PendingConfirmation(
        conversation=conversation,
        selector=selector,
        task=task,
        requester=requester,
        reply_in_slack=reply_in_slack,
        candidates=candidates,
        created_at=clock.now(),
    )
    pending = pending.model_copy(update={"asked_at": pending.created_at})
    confirmations.put(pending)
    reporter.report(
        conversation,
        QuestionAsked(candidate_labels=[candidate.label for candidate in candidates]),
    )
    logger.info(f"proposed sessions conversation={conversation.key} count={len(candidates)}")
    return pending


def _chosen_index(choice: str, candidate_count: int) -> int | None:
    # `yes` picks the only candidate; a number picks that candidate. Anything else is None.
    if choice == CONFIRM_YES:
        return 0 if candidate_count == 1 else None
    if choice.isdigit() and 1 <= int(choice) <= candidate_count:
        return int(choice) - 1
    return None


def _still_live(candidate: ConfirmationCandidate, terminals: list[Terminal]) -> bool:
    # The live terminal at the candidate's address is still the same session: same name, or
    # for a session with no name, same folder and Herdr label. Anything else now at that
    # address is a different session.
    for terminal in terminals:
        if terminal.address != candidate.address:
            continue
        if candidate.name is not None:
            return terminal.name == candidate.name
        return terminal.cwd == candidate.cwd and terminal.where == candidate.where
    return False


def confirm_session(
    *,
    conversation: Conversation,
    choice: str,
    terminal_host: TerminalHost,
    thread_map: ThreadMap,
    inbox_directory: InboxDirectory,
    confirmations: PendingConfirmations,
    reporter: Reporter,
    clock: Clock,
    project_map_source: ProjectMapSource,
    thread_link: ThreadLinkLookup | None = None,
) -> ThreadRecord | None:
    # The person's `yes` or number for the thread's open question, as the orchestrator read
    # their reply: send the stored task to the chosen session through the normal send path
    # (the thread is tied to it), or hand it to the chosen project (the thread then waits for
    # its orchestrator, see project_routing), then clear the question. Refused with nothing posted until
    # the drain has seen the requester reply (answered_at). A choice that picks nothing (`yes`
    # to several, a number out of range) asks again. A busy session or one waiting on a prompt is refused as usual, but
    # the question stays open and the reply says to answer again later. A chosen session no
    # longer running clears the question, gets a reply and TargetNotFoundError. An expired
    # question is cleared with a reply; with no question at all nothing is posted. A chosen
    # project while the project map cannot be read raises ProjectMapUnavailableError (exit 40)
    # and leaves the question and its answer as they are, so it can be confirmed again later.
    stored = confirmations.get(conversation)
    if stored is None:
        logger.info(f"confirm with no open question conversation={conversation.key}")
        return None
    pending = live_pending(stored, clock.now())
    if pending is None:
        confirmations.clear(conversation)
        reporter.report(conversation, ThreadNotice(reason=ThreadNoticeReason.QUESTION_EXPIRED))
        return None
    _require_answer_for(pending, choice)
    chosen_index = _chosen_index(choice, len(pending.candidates))
    if chosen_index is None:
        confirmations.clear_answer(conversation, clock.now())
        reporter.report(conversation, ChoiceUnclear(candidate_count=len(pending.candidates)))
        return None
    candidate = pending.candidates[chosen_index]
    gone_notice = SessionNotice(
        reason=SessionNoticeReason.PROPOSED_SESSION_GONE, session_name=candidate.label
    )
    if not _still_live(candidate, _live_terminals(terminal_host)):
        confirmations.clear(conversation)
        reporter.report(conversation, gone_notice)
        raise TargetNotFoundError(f"proposed session {candidate.address} is gone")
    logger.info(f"confirmed session conversation={conversation.key} terminal={candidate.address}")
    try:
        if candidate.project is not None:
            tied = hand_to_project(
                conversation=conversation,
                selector=candidate.address,
                text=pending.task,
                requester=pending.requester,
                reply_in_slack=pending.reply_in_slack,
                thread_link=thread_link if thread_link is not None else lambda: None,
                terminal_host=terminal_host,
                thread_map=thread_map,
                reporter=reporter,
                clock=clock,
                project_map_source=project_map_source,
                retry_choice=choice,
            )
        else:
            tied = send_to_session(
                conversation=conversation,
                selector=candidate.address,
                text=pending.task,
                requester=pending.requester,
                reply_in_slack=pending.reply_in_slack,
                terminal_host=terminal_host,
                thread_map=thread_map,
                inbox_directory=inbox_directory,
                reporter=reporter,
                clock=clock,
                retry_choice=choice,
            )
    except SessionBusyError, TargetBlockedError:
        # The question stays open and the refusal asked for an answer later: a new one.
        confirmations.clear_answer(conversation, clock.now())
        raise
    except NoExactMatchError as error:
        # Gone between the check and the send (or, for a project, no longer its orchestrator).
        confirmations.clear(conversation)
        reporter.report(conversation, gone_notice)
        raise TargetNotFoundError(f"proposed session {candidate.address} is gone") from error
    confirmations.clear(conversation)
    return tied


def _require_answer_for(pending: PendingConfirmation, choice: str) -> None:
    # The choice must rest on the requester's own reply since pan last asked: one that does
    # not decline and that says yes (for `yes`) or starts with the chosen number.
    answer_text = pending.answer_text
    if pending.answered_at is None or answer_text is None:
        logger.info(
            f"confirm refused, no reply since asked conversation={pending.conversation.key}"
        )
        raise UnansweredQuestionError(
            f"the requester has not replied to the question in thread {pending.conversation.id}"
        )
    if is_decline(answer_text):
        logger.info(f"confirm refused, the reply declines conversation={pending.conversation.key}")
        raise UnansweredQuestionError(f"the reply in thread {pending.conversation.id} declines")
    picked = says_yes(answer_text) if choice == CONFIRM_YES else picks_number(answer_text, choice)
    if not picked:
        logger.info(
            f"confirm refused, the reply does not pick {choice} conversation={pending.conversation.key}"
        )
        raise UnansweredQuestionError(
            f"the reply in thread {pending.conversation.id} does not pick {choice}"
        )


def cancel_confirmation(
    *, conversation: Conversation, confirmations: PendingConfirmations, reporter: Reporter
) -> bool:
    # The person declined or moved on: drop the question and say nothing was sent. True when
    # there was one.
    if confirmations.get(conversation) is None:
        return False
    confirmations.clear(conversation)
    reporter.report(conversation, ThreadNotice(reason=ThreadNoticeReason.NOT_SENT))
    return True
