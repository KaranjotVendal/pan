from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pan.core.events import Event
from pan.core.models import (
    AgentSessionStatus,
    BranchStatus,
    Conversation,
    InboxItem,
    InboxThread,
    LaunchdJobState,
    PendingConfirmation,
    ProjectMap,
    ReplyIndexEntry,
    ReplyMode,
    TelegramKeyboard,
    Terminal,
    TerminalRead,
    ThreadRecord,
    ThreadSource,
    WorkerStatus,
    WorktreeStatus,
)

# Every seam Protocol lives here for a single import point.


class SlackAdapter(Protocol):
    def add_reaction(self, channel: str, ts: str, name: str) -> None: ...

    def post_message(self, channel: str, thread_ts: str, text: str) -> None: ...

    # A Block Kit message with its plain-text fallback; returns the posted message's ts.
    def post_blocks(
        self, channel: str, thread_ts: str, blocks: list[dict[str, Any]], text: str
    ) -> str: ...

    # One Slack markdown block holding `markdown` (GitHub markdown, rendered by Slack), with
    # `fallback` as the notification text. Raises SlackMarkdownRejectedError when Slack refuses
    # the block, SlackPostError on any other failure.
    def post_markdown(self, channel: str, thread_ts: str, markdown: str, fallback: str) -> None: ...

    # Replace a posted message's blocks and fallback text (chat.update).
    def update_message(
        self, channel: str, ts: str, blocks: list[dict[str, Any]], text: str
    ) -> None: ...

    # A message in the thread only `user` sees (chat.postEphemeral).
    def post_ephemeral(self, channel: str, thread_ts: str, user: str, text: str) -> None: ...

    # A message's link (chat.getPermalink); None when Slack cannot give one.
    def permalink(self, channel: str, ts: str) -> str | None: ...

    # Slack's agent session status in the thread (agents.sessions.setStatus). Raises
    # SlackPostError on any failure.
    def set_session_status(
        self, channel: str, thread_ts: str, status: AgentSessionStatus
    ) -> None: ...

    def start(self) -> None: ...


class TelegramAdapter(Protocol):
    # The Telegram Bot API, as pan uses it (frontend.telegram.adapter is the only Bot API user).
    # Plain text (no parse mode) unless a send says html. Failures raise TelegramPostError.

    # Send `text` to the chat, as a reply to `reply_to` when given (sent anyway if that message
    # is gone), into the thread `thread_id` when given, with `keyboard`'s buttons under it when
    # given; returns the sent message's id. With `html`, `text` is Telegram HTML (parse mode
    # HTML), and Telegram refusing its markup raises TelegramFormatError.
    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        keyboard: TelegramKeyboard | None = None,
        thread_id: int | None = None,
        html: bool = False,
    ) -> int: ...

    # Whether the bot's Threaded Mode is on (getMe's has_topics_enabled): each new chat the
    # person opens is then a thread of the private chat.
    def topics_enabled(self) -> bool: ...

    # Rename a thread of the chat; a name it already has counts as done.
    def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None: ...

    # Replace a sent message's text; an edit that changes nothing counts as done.
    def edit_message(self, chat_id: int, message_id: int, text: str) -> None: ...

    # Take a sent message's buttons away; a message with none left counts as done.
    def remove_keyboard(self, chat_id: int, message_id: int) -> None: ...

    # Answer a button tap (stops the spinner on the person's phone), with `toast` shown briefly
    # when given.
    def answer_callback(self, callback_id: str, toast: str | None = None) -> None: ...

    # pan's acknowledgement on the person's message (the eyes reaction).
    def add_reaction(self, chat_id: int, message_id: int) -> None: ...

    # Download a file the person sent (getFile) into `destination`, a file the
    # AttachmentStore reserved. The download URL holds the token: it is never logged.
    def download_file(self, file_id: str, destination: Path) -> None: ...

    # The bot's command menu in one chat only: each (name, description), typed as /<name>.
    def set_chat_commands(self, chat_id: int, commands: Sequence[tuple[str, str]]) -> None: ...

    # Make the chat's menu button open the command list.
    def show_commands_menu(self, chat_id: int) -> None: ...


class AttachmentStore(Protocol):
    # Files the person sent pan, one private folder per conversation (data.attachments).
    # Nothing outside the store's base folder is ever written or deleted.

    # An empty private file reserved for a download, with a safe name made from `file_name`.
    # Raises OSError.
    def new_file(self, conversation: Conversation, file_name: str) -> Path: ...

    # Delete one file new_file gave out (a download that failed).
    def discard(self, path: Path) -> None: ...

    # Delete the conversation's folder (`pan done`); True when there was one.
    def remove(self, conversation: Conversation) -> bool: ...

    # Delete folders past their retention, except those of the `keep` conversations; how many
    # were deleted.
    def prune(self, now: datetime, keep: Collection[Conversation] = ()) -> int: ...


class Reporter(Protocol):
    # Shows what happened in a conversation to the people in it: frontend.slack_reporter for
    # Slack, frontend.telegram.reporter for Telegram, picked by the conversation's source. The
    # backend reports events (core.events), never wording. For a StatusChanged it returns the
    # id of the status message when it posted a new one, None when it edited the one it was
    # given; every other event returns None. A failed delivery raises ReportError (each
    # reporter its own subclass).
    def report(self, conversation: Conversation, event: Event) -> str | None: ...


# A Reporter built only when something is reported, for work that must finish even when the
# reporter cannot be built (its credentials are missing: CredentialsError).
OpenReporter = Callable[[], Reporter]


class Clock(Protocol):
    def now(self) -> datetime: ...


class IdGen(Protocol):
    def new_id(self) -> str: ...


class InboxStore(Protocol):
    def append(self, item: InboxItem) -> None: ...

    def drain(self) -> list[InboxItem]: ...


class ThreadMap(Protocol):
    # Records are kept per (conversation, session), matched on Conversation.key (source and
    # id). A conversation lookup returns its tied record, else its newest; `session_name` (a terminal name) picks that session's record
    # in the thread instead, which is how a session's own hooks reach it after it was untied.
    def get(
        self, conversation: Conversation, *, session_name: str | None = None
    ) -> ThreadRecord | None: ...

    def get_by_worktree(self, worktree_path: Path) -> ThreadRecord | None: ...

    def put(self, record: ThreadRecord) -> None: ...

    # Store the record as its thread's tie, untying any other thread tied to the same session
    # and the thread's previous session.
    def tie(self, record: ThreadRecord) -> None: ...

    def untie(self, conversation: Conversation) -> None: ...

    def record_inbox_thread(
        self,
        conversation: Conversation,
        inbox_thread_id: str,
        url: str | None,
        *,
        session_name: str | None = None,
    ) -> None: ...

    def update_status(
        self, conversation: Conversation, status: WorkerStatus, *, session_name: str | None = None
    ) -> None: ...

    # Persist the thread's reply mode (a follow-up or reopen that asks for the answer in Slack).
    def set_reply_mode(
        self, conversation: Conversation, reply_mode: ReplyMode, *, session_name: str | None = None
    ) -> None: ...

    def records(self) -> list[ThreadRecord]: ...

    # The ts of pan's status message in the thread (see ThreadRecord.status_message_ts).
    def record_status_message(
        self, conversation: Conversation, message_ts: str, *, session_name: str | None = None
    ) -> None: ...

    # The digest of the answer pan just posted to the thread (see last_answer_digest).
    def record_posted_answer(
        self, conversation: Conversation, answer_digest: str, *, session_name: str | None = None
    ) -> None: ...

    # The task the status message shows: its short label and when it started.
    def record_task(
        self,
        conversation: Conversation,
        label: str,
        started_at: datetime,
        *,
        session_name: str | None = None,
    ) -> None: ...

    # Mark the thread's no-stream-picked notice as posted (or, with `nudged` False, clear the
    # mark after a failed post), only while its record is tied and still waiting for its
    # project's orchestrator (see ProjectHandoff); True when it changed.
    def mark_handoff_nudged(
        self, conversation: Conversation, *, session_name: str, nudged: bool = True
    ) -> bool: ...

    # Untie a thread waiting for a project's orchestrator that has ended and drop its handoff,
    # only while it is still tied and waiting; True when it was.
    def end_handoff_wait(self, conversation: Conversation, *, session_name: str) -> bool: ...

    def record_session(
        self,
        conversation: Conversation,
        session_id: str,
        transcript_path: Path | None,
        *,
        session_name: str | None = None,
    ) -> None: ...


class TerminalHost(Protocol):
    # The terminal multiplexer pan runs agents in (hc today; see TerminalHostKind). Only the
    # host's adapter in src/pan/adapters/ talks to the host itself. `terminal` arguments
    # accept any address form the host reports, or a terminal name. Failures raise
    # TerminalHostError or one of its typed kinds.
    #
    # `labels` are an optional hint a host may store and filter on (hc does); a host without
    # labels ignores them. Ownership ("pan started this") never depends on labels: it comes
    # from pan's thread map (see sessions.collect_sessions).
    #
    # `parent` starts the terminal under that terminal (name or address): it outlives the
    # parent, and the host never types notes about it into the parent. None (workers, always)
    # starts it with no parent.
    def run(
        self,
        *,
        name: str,
        cwd: Path,
        argv: list[str],
        labels: dict[str, str],
        parent: str | None = None,
    ) -> Terminal: ...

    # Paste text and press Enter; raises TargetBlockedError when the target is blocked.
    def send(self, terminal: str, text: str) -> None: ...

    def read(self, terminal: str, lines: int) -> TerminalRead: ...

    # Raises TerminalGoneError when the terminal does not exist.
    def get(self, terminal: str) -> Terminal: ...

    def list_terminals(self, labels: dict[str, str] | None = None) -> list[Terminal]: ...

    # Kill then remove; a terminal that is already gone counts as removed.
    def remove(self, terminal: str) -> None: ...

    # Press the program's stop key (Escape for Claude Code): it stops its current step and
    # keeps running. Raises TerminalGoneError when the terminal does not exist.
    def interrupt(self, terminal: str) -> None: ...


class ProjectMapSource(Protocol):
    # Where pan gets its project map: data.adapters.herdrmap.HerdrmapProjectMapSource, built
    # once in frontend.wiring. Routing, `pan sessions` and the Slack sessions list read the map
    # only through this seam. `terminals` is the listing the caller works from (it still needs
    # it for turns, statuses and delivery); a source that reads the host itself, as the
    # herdrmap one does, may ignore it. The caller looks each terminal up by address, and one
    # the map does not list counts as in no project. Raises ProjectMapUnavailableError when the
    # map cannot be read. Read-only: a source never starts, sends to or changes a terminal.
    def project_map(self, terminals: list[Terminal]) -> ProjectMap: ...


class InboxDirectory(Protocol):
    # Read-only lookup of Plannotator Inbox threads, for sessions pan has no hooks in (desk
    # sessions). Never sends anything. Returns None when no open thread of that name is found
    # in the project, or when the Inbox cannot be read.
    def find_thread(self, project_path: Path, thread_name: str) -> InboxThread | None: ...


class PendingConfirmations(Protocol):
    # pan's open questions asking the person which session should get a task, one per thread
    # (see PendingConfirmation). `put` replaces the thread's question; `clear` is a no-op when
    # there is none. Reads never fail: an unreadable store counts as holding no questions.
    def get(self, conversation: Conversation) -> PendingConfirmation | None: ...

    def all_pending(self) -> list[PendingConfirmation]: ...

    def put(self, pending: PendingConfirmation) -> None: ...

    # Sets the question's answer (the latest reply wins); a no-op when there is no question.
    def mark_answered(
        self, conversation: Conversation, answered_at: datetime, answer_text: str
    ) -> None: ...

    # Clears the question's answer when pan asks again at `asked_at`; a no-op when there is no
    # question.
    def clear_answer(self, conversation: Conversation, asked_at: datetime) -> None: ...

    def clear(self, conversation: Conversation) -> None: ...


class DrainedLog(Protocol):
    # The items `pan inbox drain` handed out, kept so an action can check the message it rests
    # on. Reads never fail (an unreadable log counts as empty); `record` raises OSError when it
    # cannot write.
    def get(self, item_id: str) -> InboxItem | None: ...

    def newest_in(self, conversation: Conversation, author: str) -> InboxItem | None: ...

    def record(self, items: list[InboxItem], now: datetime) -> None: ...


class ReplyIndex(Protocol):
    # Which conversation each message belongs to, for a source that says only which message a
    # reply answers (Telegram). The gateway records every message it accepts and the reporter
    # every message it sends. Reads never fail (an unreadable index counts as empty); `record`
    # raises OSError when it cannot write.
    def lookup(
        self, source: ThreadSource, place: str, message_id: str
    ) -> ReplyIndexEntry | None: ...

    # The root of the newest request in the chat (`place`), or None when it has none.
    def latest_root(self, source: ThreadSource, place: str) -> str | None: ...

    # Forget the chat's newest request when it is `conversation` (`pan done`), so the next
    # plain message starts a new one; for a topic request, close it, so the thread's next
    # message starts a new one. Raises OSError when it cannot write.
    def forget_latest(self, conversation: Conversation) -> None: ...

    # For a topic request (Conversation.telegram_topic): the person has written in its thread
    # since it was last closed. False for any other conversation.
    def topic_request_open(self, conversation: Conversation) -> bool: ...

    # A thread's name, kept for `done` to rename the thread. Raises OSError when it cannot write.
    def record_topic_name(self, conversation: Conversation, name: str) -> None: ...

    def topic_name(self, conversation: Conversation) -> str | None: ...

    # Record `message_id` as part of `conversation` (its root is the conversation's id); the
    # person's first message of a root (never pan's) makes it the chat's newest request, and
    # the person's message in a closed topic request opens it (never the chat's newest).
    def record(
        self, conversation: Conversation, message_id: str, *, sent_by_pan: bool, now: datetime
    ) -> None: ...


class GitWorktreeAdapter(Protocol):
    # Creating a worktree raises SpawnError; the other methods raise GitWorktreeError.
    def create_worktree(self, repo: Path, branch: str, base: Path) -> Path: ...

    # Read-only: changes nothing in the worktree or its repository.
    def worktree_status(self, path: Path) -> WorktreeStatus: ...

    # Read-only. None when the repository has no such local branch.
    def branch_status(self, repo: Path, branch: str) -> BranchStatus | None: ...

    # `force` also removes a worktree holding uncommitted or untracked files.
    def remove_worktree(self, path: Path, *, force: bool) -> None: ...

    # Drop the repository's records of worktrees whose folders are gone.
    def prune_worktrees(self, repo: Path) -> None: ...

    # `force` (-D) also deletes a branch whose commits are not merged (-d refuses it).
    def delete_branch(self, repo: Path, branch: str, *, force: bool) -> None: ...


class AgentLauncher(Protocol):
    # Starts a worker agent in a new terminal named `name`, in the worktree, with the task
    # brief as its first task; continue_session resumes the worktree's last conversation.
    # The orchestrator (spawn_worker) owns ThreadRecord construction, since the record's
    # conversation is not the launcher's.
    def launch(
        self,
        name: str,
        worktree: Path,
        brief: str,
        labels: dict[str, str],
        *,
        continue_session: bool = False,
    ) -> Terminal: ...


class InboxWatcher(Protocol):
    def on_inbox_changed(self) -> None: ...

    def start(self) -> None: ...


class DeskInstructions(Protocol):
    # The pan desk's own AGENTS.md (data/desk_instructions.py). `install` writes pan's copy
    # into the desk's folder, creating it private when missing; it keeps an AGENTS.md pan did
    # not write and never raises. True when the file was written.
    def install(self, folder: Path) -> bool: ...


class ServiceManager(Protocol):
    # pan's per-user launchd agents (see `pan service`). Only the launchd adapter in
    # src/pan/adapters/launchd.py runs launchctl or writes the LaunchAgents folder. Failures
    # raise ServiceError.
    def plist_installed(self, label: str) -> bool: ...

    # Write the agent's plist into the LaunchAgents folder and return its path.
    def write_plist(self, label: str, content: str) -> Path: ...

    # Delete the agent's plist; returns False when there was none.
    def remove_plist(self, label: str) -> bool: ...

    def ensure_directory(self, path: Path) -> None: ...

    # None when launchd has no job of that label loaded.
    def job_state(self, label: str) -> LaunchdJobState | None: ...

    def bootstrap(self, plist_path: Path) -> None: ...

    # Unload the job; a job that is already gone counts as unloaded.
    def bootout(self, label: str) -> None: ...
