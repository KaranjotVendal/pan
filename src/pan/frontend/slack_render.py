from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, assert_never

from pydantic import BaseModel

from pan.backend.delivery import is_agent_session
from pan.backend.spawn import start_failed_text
from pan.core.events import (
    ChoiceUnclear,
    CleanupFailed,
    NoSessionMatches,
    NotDelivered,
    NotDeliveredReason,
    PrivateDetails,
    QuestionAsked,
    SessionClosed,
    SessionNotice,
    SessionNoticeReason,
    StartFailed,
    ThreadNotice,
    ThreadNoticeReason,
    WorkKept,
)
from pan.core.models import AgentStatus, SessionSummary, StatusState, WorkerStatus
from pan.frontend.slack_format import to_slack_mrkdwn
from pan.utils.config import SESSIONS_SLACK_MAX_COUNT
from pan.utils.text import status_label

# What pan's messages in a thread look like, from the events the backend reports
# (core.events). Everything here is pure: the blocks and texts are built from an event and the
# time, and frontend.slack_reporter only sends them. Every plain line is converted to Slack
# mrkdwn at the single egress (slack_format.to_slack_mrkdwn, through slack_post).

STATUS_TITLES: dict[StatusState, str] = {
    StatusState.WORKING: "Working",
    StatusState.WAITING: "Waiting for you",
    StatusState.FINISHED: "Finished",
    StatusState.CLOSED: "Closed",
    StatusState.STOPPED: "Stopped",
}

_SECONDS_PER_MINUTE = 60
_MINUTES_PER_HOUR = 60


def escape_mrkdwn(text: str) -> str:
    # Slack's three control characters, so text from a person or a session is shown as is.
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class TextMarkup(BaseModel, frozen=True):
    # How one source marks up the wording below, so each source gets the same words in its own
    # form. `mention` is what the person types before a command ("@pan " in Slack, nothing in
    # a private Telegram chat); `command_quote` sets off a command to type. `escape`, `emphasized`,
    # `code` and `link` shape text in the status, details and sessions messages; text from a
    # person or a session passes through `escape` (or `emphasized` / `code`) only.
    mention: str
    command_quote: str
    escape: Callable[[str], str]
    emphasized: Callable[[str], str]
    code: Callable[[str], str]
    link: Callable[[str, str], str]

    def command(self, words: str) -> str:
        # A command for the person to type, as they type it: "`@pan done`" in Slack.
        return f"{self.command_quote}{self.mention}{words}{self.command_quote}"


def elapsed_text(elapsed: timedelta) -> str | None:
    # "4m", "2h 5m"; None under a minute, which is not worth showing.
    total_minutes = int(elapsed.total_seconds()) // _SECONDS_PER_MINUTE
    if total_minutes < 1:
        return None
    hours, minutes = divmod(total_minutes, _MINUTES_PER_HOUR)
    if hours == 0:
        return f"{minutes}m"
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def slack_time(moment: datetime) -> str:
    # A time Slack shows in each reader's own time zone, with a UTC fallback.
    utc_moment = moment.astimezone(UTC)
    return f"<!date^{int(utc_moment.timestamp())}^{{time}}|{utc_moment:%H:%M} UTC>"


def status_text(state: StatusState, label: str | None) -> str:
    # The plain-text fallback (notifications, clients without blocks).
    title = STATUS_TITLES[state]
    return f"{title}: {label}" if label else title


def status_context_text(
    *,
    session_name: str,
    started_at: datetime | None,
    now: datetime,
    replies_in_thread: bool,
) -> str:
    parts = [escape_mrkdwn(session_name)]
    if started_at is not None:
        elapsed = elapsed_text(now - started_at)
        if elapsed is not None:
            parts.append(f"{elapsed} elapsed")
    parts.append(f"updated {slack_time(now)}")
    if replies_in_thread:
        parts.append("answers posted here")
    return " · ".join(parts)


def handoff_line(
    session_name: str,
    project: str | None,
    *,
    awaiting_handoff: bool,
    escape: Callable[[str], str] = escape_mrkdwn,
) -> str | None:
    # "Handed to <project>" while the project's orchestrator picks a stream, then "Handed to
    # <stream> in <project>"; None for a thread never handed to a project.
    if project is None:
        return None
    if awaiting_handoff:
        return f"Handed to {escape(project)}"
    return f"Handed to {escape(session_name)} in {escape(project)}"


def status_blocks(
    state: StatusState,
    *,
    session_name: str,
    label: str | None,
    started_at: datetime | None,
    now: datetime,
    replies_in_thread: bool = False,
    detail: str | None = None,
    project: str | None = None,
    awaiting_handoff: bool = False,
) -> list[dict[str, Any]]:
    # A section with the state in bold and the task label under it (and, when waiting, what
    # the session waits for; for a thread handed to a project, where the work went), then a
    # context line: session name, elapsed and updated time.
    lines = [f"*{STATUS_TITLES[state]}*"]
    if label:
        lines.append(escape_mrkdwn(label))
    if detail:
        lines.append(f"_{escape_mrkdwn(status_label(detail))}_")
    handed_line = handoff_line(session_name, project, awaiting_handoff=awaiting_handoff)
    if handed_line is not None:
        lines.append(handed_line)
    context = status_context_text(
        session_name=session_name,
        started_at=started_at,
        now=now,
        replies_in_thread=replies_in_thread,
    )
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": context}]},
    ]


def _inbox_line(details: PrivateDetails, markup: TextMarkup) -> str:
    # The session's Inbox thread: a link once captured, else its name; a name pan only
    # suggested to a desk session is shown as the alternative it is.
    name = details.inbox_thread_name
    if details.inbox_thread_url:
        shown_name = markup.escape(name) if name else "open"
        return f"Inbox thread: {markup.link(details.inbox_thread_url, shown_name)}"
    if name and details.inbox_thread_known:
        return f'Inbox thread: "{markup.escape(name)}"'
    if name:
        return f'Inbox thread: its existing one, or "{markup.escape(name)}"'
    return "Inbox thread: none yet"


def private_details_text(details: PrivateDetails, markup: TextMarkup | None = None) -> str:
    # The details only the requester sees (an ephemeral message): the session, its terminal
    # and its Inbox thread, whose link is on this machine and useless to anyone else.
    markup = markup if markup is not None else SLACK_MARKUP
    lines = [f"Details for {markup.escape(details.session_name)} (only visible to you)"]
    lines.append(_inbox_line(details, markup))
    if details.terminal_address:
        lines.append(f"Terminal: {markup.escape(details.terminal_address)}")
    return "\n".join(lines)


# `pan sessions --show` in Slack: the sessions the orchestrator picked, in its order, sent to
# the requester alone. The text is Slack mrkdwn, posted as is (chat.postEphemeral).
SESSIONS_IDLE_TITLE = "Idle"
# A Herdr location's tab number ("jiracli-generate / 1"), which says nothing to a reader.
_WHERE_TAB_NUMBER = re.compile(r" / \d+$")
SESSIONS_EMPTY_TEXT = "No sessions running."
SESSIONS_NONE_SHOWN_TEXT = "None of those sessions is running."
SESSIONS_TITLE = "Your sessions"
SESSIONS_HEADER = f"*{SESSIONS_TITLE}*"

_SESSIONS_GROUP_FOR_AGENT: dict[AgentStatus, str] = {
    AgentStatus.BLOCKED: STATUS_TITLES[StatusState.WAITING],
    AgentStatus.WORKING: STATUS_TITLES[StatusState.WORKING],
    AgentStatus.IDLE: SESSIONS_IDLE_TITLE,
    AgentStatus.DONE: STATUS_TITLES[StatusState.FINISHED],
    AgentStatus.ERROR: STATUS_TITLES[StatusState.STOPPED],
}
# For a live agent hc reports no known status for: what pan recorded. The terminal is live,
# so never Stopped (as in status_message._STATE_FOR_LIVE_RECORD): a recorded failure reads as idle.
_SESSIONS_GROUP_FOR_PAN_STATUS: dict[WorkerStatus, str] = {
    WorkerStatus.SPAWNING: STATUS_TITLES[StatusState.WORKING],
    WorkerStatus.RUNNING: STATUS_TITLES[StatusState.WORKING],
    WorkerStatus.BLOCKED: STATUS_TITLES[StatusState.WAITING],
    WorkerStatus.IDLE: SESSIONS_IDLE_TITLE,
    WorkerStatus.DONE: STATUS_TITLES[StatusState.FINISHED],
    WorkerStatus.FAILED: SESSIONS_IDLE_TITLE,
}
# Before each session listed under a project heading. Em spaces, which Slack does not
# collapse, so the indent survives.
_PROJECT_MEMBER_INDENT = "\u2003\u2003"
# Emphasis characters that would garble text shown inside **bold** or _italic_.
_EMPHASIS_CHARACTERS = re.compile(r"[*~`]")
# An underscore not inside a word (`snake_case` is safe), which Slack can read as italics.
_LOOSE_UNDERSCORE = re.compile(r"(?<![^\W_])_|_(?![^\W_])")


def session_group(summary: SessionSummary) -> str | None:
    # The group a session is listed under; None for a terminal that is not an agent session
    # (delivery.is_agent_session: a shell, a dev server), unless it is a pan worker still
    # booting. A Claude session reports no status
    # until its first turn ends (see delivery.is_ready), so it and an unknown status
    # fall back to pan's record. With no record, a Claude session with no status is most
    # often one nobody has asked anything yet, so it counts as idle; an unknown status as
    # working.
    group = _SESSIONS_GROUP_FOR_AGENT.get(summary.agent_status)
    if group is not None:
        return group
    if not is_agent_session(summary.agent, summary.agent_status):
        booting = summary.pan_status is WorkerStatus.SPAWNING
        return STATUS_TITLES[StatusState.WORKING] if booting else None
    if summary.pan_status is not None:
        return _SESSIONS_GROUP_FOR_PAN_STATUS[summary.pan_status]
    if summary.agent_status is AgentStatus.NONE:
        return SESSIONS_IDLE_TITLE
    return STATUS_TITLES[StatusState.WORKING]


def listed_sessions(
    summaries: list[SessionSummary], orchestrator_name: str
) -> list[SessionSummary]:
    # The sessions Slack lists: not pan's own orchestrator, not plain shells.
    return [
        summary
        for summary in summaries
        if summary.name != orchestrator_name and session_group(summary) is not None
    ]


def plain_mrkdwn(text: str) -> str:
    # Free text made safe to wrap in **bold** or _italic_: control characters escaped and
    # emphasis characters dropped.
    without_emphasis = _EMPHASIS_CHARACTERS.sub("", escape_mrkdwn(text))
    return " ".join(_LOOSE_UNDERSCORE.sub("", without_emphasis).split())


def _slack_emphasized(text: str) -> str:
    plain = plain_mrkdwn(text)
    return f"*{plain}*" if plain else ""


def _slack_code(text: str) -> str:
    # In code format so Slack reads nothing in it as markup.
    return f"`{escape_mrkdwn(text).replace('`', '')}`"


def _slack_link(target: str, label: str) -> str:
    return f"<{target}|{label}>"


def _unchanged(text: str) -> str:
    return text


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _labelled_link(target: str, label: str) -> str:
    return f"{label} ({target})"


# Slack: lines are GFM converted at the egress, the status, details and sessions texts mrkdwn.
SLACK_MARKUP = TextMarkup(
    mention="@pan ",
    command_quote="`",
    escape=escape_mrkdwn,
    emphasized=_slack_emphasized,
    code=_slack_code,
    link=_slack_link,
)
# No markup at all, for a source that shows text as sent (a private Telegram chat, where every
# message is to pan, so no mention either): text from a person or a session is shown as typed.
PLAIN_MARKUP = TextMarkup(
    mention="",
    command_quote='"',
    escape=_unchanged,
    emphasized=_one_line,
    code=_unchanged,
    link=_labelled_link,
)


def session_display_name(summary: SessionSummary) -> str:
    # Words, never an address or a path: the task label, the Inbox thread, the terminal name,
    # the Herdr location without its tab number, then the folder name.
    where = _WHERE_TAB_NUMBER.sub("", summary.where) if summary.where else None
    return summary.label or summary.inbox_thread_name or summary.name or where or summary.cwd.name


def sessions_to_show(
    summaries: list[SessionSummary],
    orchestrator_name: str,
    addresses: list[str],
    *,
    max_count: int = SESSIONS_SLACK_MAX_COUNT,
) -> list[SessionSummary]:
    # The listed sessions at the given terminal addresses, in the order given, each once, at
    # most max_count. An address that is not a listed session is dropped. The list then
    # groups them by project, each project where its first one was (sessions_by_project).
    by_address = {
        summary.address: summary for summary in listed_sessions(summaries, orchestrator_name)
    }
    shown: list[SessionSummary] = []
    for address in addresses:
        summary = by_address.get(address)
        if summary is not None and summary not in shown:
            shown.append(summary)
    return shown[:max_count]


def _session_line(summary: SessionSummary, permalinks: dict[str, str], markup: TextMarkup) -> str:
    line = f"• {markup.emphasized(session_display_name(summary))} · {session_group(summary)}"
    if summary.branch:
        line = f"{line} · {markup.code(summary.branch)}"
    link = permalinks.get(summary.thread_ts) if summary.thread_ts else None
    return f"{line} · {markup.link(link, 'thread')}" if link else line


def sessions_by_project(selected: list[SessionSummary]) -> list[list[SessionSummary]]:
    # The sessions grouped by project, each project where its first chosen session was, and
    # the chosen order kept inside each. A session in no project is a group of its own.
    groups: dict[str, list[SessionSummary]] = {}
    for summary in selected:
        groups.setdefault(summary.project_root or summary.address, []).append(summary)
    return list(groups.values())


def _project_heading(group: list[SessionSummary], markup: TextMarkup) -> str | None:
    # Only a project gets a heading; a session in no project is listed on its own line, so
    # standalone sessions sharing a space label never repeat a heading.
    first = group[0]
    if first.project is None or first.project_root is None:
        return None
    return markup.emphasized(first.project) or markup.emphasized(first.project_root)


def render_sessions_for_slack(
    selected: list[SessionSummary],
    permalinks: dict[str, str],
    *,
    any_running: bool = True,
    markup: TextMarkup | None = None,
) -> str:
    # `selected` comes from sessions_to_show. `permalinks` maps a session's thread_ts to its
    # thread's link; a session without one is listed without a link. A project's sessions are
    # listed together under its name, indented so a standalone session after them does not
    # read as one of them.
    if not selected:
        return SESSIONS_NONE_SHOWN_TEXT if any_running else SESSIONS_EMPTY_TEXT
    markup = markup if markup is not None else SLACK_MARKUP
    lines = [markup.emphasized(SESSIONS_TITLE)]
    for group in sessions_by_project(selected):
        heading = _project_heading(group, markup)
        if heading is None:
            lines.extend(_session_line(summary, permalinks, markup) for summary in group)
            continue
        lines.append(heading)
        lines.extend(
            f"{_PROJECT_MEMBER_INDENT}{_session_line(summary, permalinks, markup)}"
            for summary in group
        )
    return "\n".join(lines)


def screen_text(screen: str) -> str:
    # A session's cleaned screen lines (ScreenCaptured), labelled as what they are.
    return f"Screen text (no transcript yet):\n```\n{screen}\n```"


# The one-line notices pan posts in a thread. Each is a template: {mention} and {quote} come from
# the source's TextMarkup (mention_texts), so a command to type reads right in each source. The
# constants are the Slack wording.
_UNTIED_THREAD_TEMPLATE = "this thread isn't tied to a session; {mention}sessions lists them"
NO_SESSION_REPLY = "This thread has no session."
NOT_SENT_REPLY = "Not sent."
EXPIRED_REPLY = "Not sent: that question expired. Send the message again."
# An action refused because the message it rests on (--item) cannot be used: unknown, not the
# sender's newest in the thread, or not from the requester. No session names or paths.
UNUSABLE_ITEM_REPLY = "I couldn't act on that message; please send the request again."
# Posted once when a project's orchestrator ended its turn without picking a stream.
_NO_STREAM_PICKED_TEMPLATE = (
    "No stream picked yet. Name one with {quote}{mention}to <stream>{quote}."
)
# How to start new work instead, offered when a `to` selector matches no session at all.
_NEW_WORK_WORDS = "new: <your text>"

_THREAD_NOTICE_TEMPLATES: dict[ThreadNoticeReason, str] = {
    ThreadNoticeReason.THREAD_NOT_TIED: _UNTIED_THREAD_TEMPLATE,
    ThreadNoticeReason.NO_SESSION: NO_SESSION_REPLY,
    ThreadNoticeReason.QUESTION_EXPIRED: EXPIRED_REPLY,
    ThreadNoticeReason.NOT_SENT: NOT_SENT_REPLY,
    ThreadNoticeReason.MESSAGE_UNUSABLE: UNUSABLE_ITEM_REPLY,
    ThreadNoticeReason.NO_STREAM_PICKED: _NO_STREAM_PICKED_TEMPLATE,
    ThreadNoticeReason.INTERRUPT_NOT_ALLOWED: (
        "Only the person who started this session can interrupt it."
    ),
}

# Each takes the session's name as {name}, and {mention} and {quote} as above.
_SESSION_NOTICE_TEMPLATES: dict[SessionNoticeReason, str] = {
    SessionNoticeReason.DESK_SESSION_ENDED: (
        "{name} has ended, and pan does not reopen sessions it did not start; "
        "start one with {mention}new: <task>, or send to another with {mention}to <name>: <task>"
    ),
    SessionNoticeReason.THREAD_UNTIED: (
        "untied this thread from {name}; the session was not stopped"
    ),
    SessionNoticeReason.DESK_SESSION_UNTIED: (
        "Untied this thread from {name}; pan never closes sessions it didn't start."
    ),
    SessionNoticeReason.NOT_CLOSED_WORKING: (
        "{name} is still working; send {quote}{mention}done{quote} when it finishes, "
        "or {quote}{mention}done --discard{quote} to stop it now."
    ),
    SessionNoticeReason.NOT_CLOSED_WAITING_ON_PROMPT: (
        "{name} is waiting on a prompt; answer it at the terminal and send "
        "{quote}{mention}done{quote} again, or {quote}{mention}done --discard{quote} to stop it now."
    ),
    SessionNoticeReason.FOLDER_OUTSIDE_WORKTREES: (
        "{name}'s folder is not in pan's worktree folder; pan never removes it."
    ),
    SessionNoticeReason.FOLDER_IS_MAIN_REPOSITORY: (
        "{name}'s folder is a main repository; pan never removes it."
    ),
    SessionNoticeReason.WORKTREE_UNREADABLE: "Could not read {name}'s worktree; kept it.",
    SessionNoticeReason.PROPOSED_SESSION_GONE: "{name} is no longer running; not sent",
    SessionNoticeReason.PROJECT_ORCHESTRATOR_ENDED: (
        "The {name} orchestrator has ended. Name a session with {quote}{mention}to <name>{quote} "
        "or start fresh with {quote}{mention}new: <your text>{quote}."
    ),
    SessionNoticeReason.INTERRUPTED: "Interrupted {name}; the session is still open.",
    SessionNoticeReason.NOT_INTERRUPTED_DESK_SESSION: (
        "pan did not start {name}, so it never interrupts it."
    ),
    SessionNoticeReason.NOT_INTERRUPTED_NOT_RUNNING: (
        "{name} is not running; there is nothing to interrupt."
    ),
}


def _filled(template: str, markup: TextMarkup, **values: str) -> str:
    return template.format(mention=markup.mention, quote=markup.command_quote, **values)


UNTIED_THREAD_REPLY = _filled(_UNTIED_THREAD_TEMPLATE, SLACK_MARKUP)
NO_STREAM_PICKED_REPLY = _filled(_NO_STREAM_PICKED_TEMPLATE, SLACK_MARKUP)
NEW_WORK_HINT = f"{SLACK_MARKUP.mention}{_NEW_WORK_WORDS}"

# The events slack_reporter posts as one plain line in the thread.
LineEvent = (
    QuestionAsked
    | ChoiceUnclear
    | ThreadNotice
    | SessionNotice
    | NotDelivered
    | StartFailed
    | NoSessionMatches
    | WorkKept
    | CleanupFailed
    | SessionClosed
)


def _numbers_phrase(count: int) -> str:
    numbers = [str(number) for number in range(1, count + 1)]
    return f"{', '.join(numbers[:-1])} or {numbers[-1]}"


def question_text(candidate_labels: list[str]) -> str:
    if len(candidate_labels) == 1:
        return f"Send this to {candidate_labels[0]}? Reply yes."
    numbered = "\n".join(
        f"{number}. {label}" for number, label in enumerate(candidate_labels, start=1)
    )
    return f"Which session? Reply {_numbers_phrase(len(candidate_labels))}:\n{numbered}"


def reask_text(candidate_count: int) -> str:
    if candidate_count == 1:
        return "Reply yes to send it, or anything else to cancel."
    return f"Reply {_numbers_phrase(candidate_count)} to choose, or anything else to cancel."


# Tap-to-answer, in Slack and Telegram alike. Each button under pan's question sends
# `pan:<choice>`, the choice being what the person would type: `yes` or `no` for one
# candidate, a number or `none` for several (`no` and `none` already read as a decline). A
# gateway takes a tap as that typed reply.
CHOICE_DATA_PREFIX = "pan:"
YES_CHOICE = "yes"
NO_CHOICE = "no"
NONE_CHOICE = "none"
_CHOICE_LABELS = {YES_CHOICE: "Yes", NO_CHOICE: "No", NONE_CHOICE: "None"}
# A tap's data: the prefix, then yes, no, none or one digit from 1 to 9. Anything else is not
# a button pan made.
_TAPPED_CHOICE = re.compile(rf"^{re.escape(CHOICE_DATA_PREFIX)}(yes|no|none|[1-9])$")
# The answers to a refused tap: the question is no longer asked (answered, expired, forgotten,
# or a newer one replaced it), or someone other than the person pan asked tapped it.
CLOSED_QUESTION_TEXT = "This question has closed."
NOT_THE_REQUESTER_TEXT = "Only the person who asked can answer this."
# The Slack actions block under pan's question: this prefix, then a fingerprint of the
# candidates, so a tap on an older question in the same thread is told from one on the
# question pan asks now.
_QUESTION_BLOCK_ID_PREFIX = "pan_question_"
_QUESTION_FINGERPRINT_LENGTH = 12


def choice_label(choice: str) -> str:
    # What the button for `choice` shows: Yes, No, None or the number.
    return _CHOICE_LABELS.get(choice, choice)


def question_choices(candidate_count: int) -> list[str]:
    # Yes and No for one candidate; 1, 2, ... and None for several.
    if candidate_count == 1:
        return [YES_CHOICE, NO_CHOICE]
    return [str(number) for number in range(1, candidate_count + 1)] + [NONE_CHOICE]


def tapped_choice(data: str | None) -> str | None:
    # The choice a tap sends (`yes`, `no`, `none` or a digit), or None for any other data.
    if data is None:
        return None
    matched = _TAPPED_CHOICE.match(data)
    return matched.group(1) if matched is not None else None


def question_block_id(candidate_labels: list[str]) -> str:
    fingerprint = hashlib.sha256("\n".join(candidate_labels).encode()).hexdigest()
    return f"{_QUESTION_BLOCK_ID_PREFIX}{fingerprint[:_QUESTION_FINGERPRINT_LENGTH]}"


def question_blocks(candidate_labels: list[str]) -> list[dict[str, Any]]:
    # pan's question as today's text, then a button per choice; each button's action_id and
    # value are the data the tap sends (`pan:<choice>`).
    buttons = [
        {
            "type": "button",
            "action_id": f"{CHOICE_DATA_PREFIX}{choice}",
            "value": f"{CHOICE_DATA_PREFIX}{choice}",
            "text": {"type": "plain_text", "text": choice_label(choice)},
        }
        for choice in question_choices(len(candidate_labels))
    ]
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": to_slack_mrkdwn(question_text(candidate_labels))},
        },
        {"type": "actions", "block_id": question_block_id(candidate_labels), "elements": buttons},
    ]


def picked_line(picker: str, choice: str) -> str:
    return f"<@{picker}> picked {choice_label(choice)}"


def picked_question_blocks(
    tapped_blocks: list[dict[str, Any]], picker: str, choice: str
) -> list[dict[str, Any]]:
    # pan's question once tapped: its blocks without the buttons, and who picked what.
    kept = [block for block in tapped_blocks if block.get("type") != "actions"]
    context = {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": picked_line(picker, choice)}],
    }
    return [*kept, context]


def not_delivered_text(refusal: NotDelivered, markup: TextMarkup | None = None) -> str:
    # A refused answer to pan's question says to send the same choice again later.
    retry_hint = (
        f"reply {refusal.retry_choice} again later, or anything else to cancel."
        if refusal.retry_choice
        else None
    )
    name = refusal.session_name
    if refusal.reason is NotDeliveredReason.BUSY:
        mention = (markup if markup is not None else SLACK_MARKUP).mention
        return f"{name} is busy; {retry_hint or f'try again, or {mention}check'}"
    reply = f"{name} is waiting on a prompt at the terminal; nothing was sent"
    return f"{reply}; {retry_hint}" if retry_hint else reply


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def kept_reply(kept: WorkKept, markup: TextMarkup | None = None) -> str:
    unsaved = [
        _counted(count, noun)
        for count, noun in (
            (kept.uncommitted_files, "uncommitted file"),
            (kept.unpushed_commits, "unpushed commit"),
        )
        if count
    ]
    return (
        f"{kept.session_name} has {' and '.join(unsaved)}; kept it. "
        f"Push or commit them, or send "
        f"{(markup if markup is not None else SLACK_MARKUP).command('done --discard')}."
    )


def closed_reply(closed: SessionClosed) -> str:
    # Says what this run removed and nothing more, so a retry after a half-finished cleanup
    # reports only the part it did.
    name = closed.session_name
    if closed.worktree_removed and closed.branch_deleted:
        return f"Closed {name} and removed its worktree and branch."
    if closed.worktree_removed:
        return f"Closed {name} and removed its worktree."
    if closed.branch_deleted:
        return f"Closed {name} and removed its branch; its worktree was already gone."
    if closed.repo_known:
        return f"Closed {name}; its worktree and branch were already gone."
    return f"Closed {name}; its worktree was already gone."


def line_text(  # noqa: C901 - one flat case per LineEvent type
    event: LineEvent, markup: TextMarkup | None = None
) -> str:
    # The one line pan posts in the thread for `event`, in the source's markup (Slack's by
    # default). One case per event type keeps the match exhaustive (assert_never); splitting
    # it would only move cases elsewhere.
    markup = markup if markup is not None else SLACK_MARKUP
    match event:
        case QuestionAsked():
            return question_text(event.candidate_labels)
        case ChoiceUnclear():
            return reask_text(event.candidate_count)
        case ThreadNotice():
            return _filled(_THREAD_NOTICE_TEMPLATES[event.reason], markup)
        case SessionNotice():
            return _filled(_SESSION_NOTICE_TEMPLATES[event.reason], markup, name=event.session_name)
        case NotDelivered():
            return not_delivered_text(event, markup)
        case StartFailed():
            return start_failed_text(event)
        case NoSessionMatches():
            return (
                f'no session matches "{event.selector}"; to start new work send '
                f"{markup.command(_NEW_WORK_WORDS)}"
            )
        case WorkKept():
            return kept_reply(event, markup)
        case CleanupFailed():
            return (
                f"Closed {event.session_name}, but could not remove its worktree or branch; "
                f"send {markup.command('done')} to try again, or remove {event.worktree_path} "
                "by hand."
            )
        case SessionClosed():
            return closed_reply(event)
        case _:
            assert_never(event)
