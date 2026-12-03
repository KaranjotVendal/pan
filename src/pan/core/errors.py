from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pan.core.models import Conversation, Terminal


class PanError(Exception): ...


class UnauthorizedSenderError(PanError): ...


class ConfigMissingError(PanError): ...


class ConfigNotFoundError(ConfigMissingError):
    # The config file does not exist; its parent also covers an unreadable or invalid one.
    ...


class CredentialsError(PanError): ...


class InboxError(PanError): ...


class ThreadNotFoundError(PanError): ...


class SpawnError(PanError): ...


# pan has no worker brief worded for the request's source yet (only Slack has one; the X brief
# arrives with MOB-87). Raised before anything is created, so nothing is left behind.
class BriefUnavailableError(PanError): ...


# Any failure from the terminal host behind the TerminalHost seam. Callers outside the
# adapters catch this; a host adapter may raise its own subclass for host-specific failures
# (the hc adapter raises HcError) and raises the typed kinds below for the cases pan handles.
class TerminalHostError(PanError): ...


# The terminal does not exist or its program has ended.
class TerminalGoneError(TerminalHostError): ...


# The terminal is waiting on a person (a permission prompt or a question).
# pan never forces input past it.
class TargetBlockedError(TerminalHostError): ...


# A live terminal already holds the requested name.
class TerminalNameTakenError(TerminalHostError): ...


# A reporter could not deliver what the backend reported (core.seams.Reporter). The backend
# catches this; each reporter raises its own subclass.
class ReportError(PanError): ...


class SlackPostError(ReportError): ...


# The Telegram Bot API refused or failed a send, an edit or a read (frontend.telegram). Its
# message never holds the error's own text, which can carry the bot token.
class TelegramPostError(ReportError): ...


class TelegramFormatError(TelegramPostError):
    # Telegram refused a formatted (HTML) message: markup it could not parse, or a length it
    # counted differently. The reporter sends the same part again as plain text.
    ...


class TelegramFileTooBigError(TelegramPostError):
    # Telegram refused to hand over a file: larger than the Bot API's download limit.
    ...


class TargetNotFoundError(PanError): ...


# `pan send --to <selector>` found no exact match (or several sessions share the label), or
# the selector is not in the person's message pan recorded for --item, so nothing was sent and
# nothing was posted: the orchestrator proposes a session with
# `pan propose` and the person confirms it in the thread.
class NoExactMatchError(PanError): ...


# The session was not started by pan (a desk session): pan never stops, removes or reopens
# it.
class NotPanSessionError(PanError): ...


# The session is busy (working, or in a state pan cannot read), so nothing was typed into
# it: typing could land in the middle of what someone is doing there.
class SessionBusyError(PanError): ...


# `done` found work that closing the session would lose (uncommitted files, or commits not
# pushed or merged), so it kept the session, its worktree and its branch.
class UnsavedWorkError(PanError): ...


# A git command reading or cleaning up a worker's worktree or branch failed. Retrying may
# work (the cleanup picks up where it stopped).
class GitWorktreeError(PanError): ...


# `done` will never remove this folder: it is outside pan's worktree folder, or it is a
# repository's main worktree. Retrying cannot change that.
class UnsafeWorktreeError(PanError): ...


# `pan sessions` could not send the list to the requester privately (an ephemeral message),
# so nothing was posted: the orchestrator says so in the thread, without the list.
class PrivateMessageError(PanError): ...


# `pan done --discard` was asked for, but the person's message pan recorded for --item is not
# `done --discard` (or there is no such item in the thread): only the person may throw away unsaved work. Nothing was touched or posted.
class DiscardNotRequestedError(PanError): ...


# `pan confirm --choice` with no reply from the requester in the thread since pan last asked
# (`pan inbox drain` marks the question answered), or a reply that declines or does not hold
# the chosen number. Nothing was sent or posted.
class UnansweredQuestionError(PanError): ...


# A thread from X asked to reach a session that already exists (pan send, pan propose). Text
# from X is someone else's text, so until the X safety gate (MOB-87) is in place X may only
# start new sessions. Nothing was sent or posted.
class XSourceRefusedError(PanError): ...


# `pan handoff` on a thread that is not waiting for a project's orchestrator to pick a stream
# (never handed to a project, already handed on, or untied). Nothing was tied or posted.
class NotAwaitingHandoffError(PanError): ...


# `pan handoff --to <selector>` names no live agent session. Nothing was tied or posted.
class HandoffTargetNotFoundError(PanError): ...


# `pan handoff --to <selector>` names a live session outside the project the thread was handed
# to: only that project's orchestrator and its streams may take it. Nothing was tied or posted.
class TargetInOtherProjectError(PanError): ...


# pan could not read its project map (herdrmap is missing, failed, timed out or printed a map
# pan cannot read), so it sees no projects. Only the commands that need a project raise it
# (`pan send --project`, `pan handoff`, confirming a proposed project); nothing was sent or
# tied. Everything else treats every session as standalone. A source adapter may raise its own
# subclass (the herdrmap adapter raises HerdrmapError).
class ProjectMapUnavailableError(PanError): ...


# `pan share` was given no usable link: not one https URL with a host and no spaces, a URL or
# note too long, or more input than it reads. Nothing was posted or queued.
class InvalidShareError(PanError): ...


# `pan share` has no `share` section (channel and author) in the config. Nothing was posted or
# queued.
class ShareNotConfiguredError(PanError): ...


class ShareNotQueuedError(PanError):
    # `pan share` posted the link but could not queue the request in pan's inbox. Carries the
    # thread it posted, so the CLI still prints its link and the phone does not retry blindly;
    # pan says in that thread how to try again (when that post works too).
    def __init__(self, conversation: Conversation) -> None:
        self.conversation = conversation
        super().__init__(f"posted the share in thread {conversation.id} but could not queue it")


# Installing, loading, unloading or reading pan's launchd agents failed (`pan service`).
class ServiceError(PanError): ...


class TargetAmbiguousError(PanError):
    # Carries the ambiguous candidates so the CLI boundary and the orchestrator can list
    # each one's address, name and Herdr app label for the user to re-target by a precise
    # address or name. str(self) renders that candidate list.
    def __init__(self, selector: str, candidates: list[Terminal]) -> None:
        self.selector = selector
        self.candidates = candidates
        rendered = "; ".join(
            f"{candidate.address} (name={candidate.name or '-'}, where={candidate.where or '-'})"
            for candidate in candidates
        )
        super().__init__(f"ambiguous selector '{selector}': {rendered}")
