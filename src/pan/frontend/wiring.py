from __future__ import annotations

from functools import cached_property

from pan.backend.confirmations import FilePendingConfirmations, confirmations_path
from pan.core.errors import ConfigMissingError
from pan.core.events import Event
from pan.core.models import Conversation, PanConfig, TelegramConfig, ThreadSource
from pan.core.seams import (
    Clock,
    GitWorktreeAdapter,
    InboxDirectory,
    OpenReporter,
    ProjectMapSource,
    Reporter,
    SlackAdapter,
    TelegramAdapter,
    TerminalHost,
)
from pan.data.adapters.git_worktree import ShellGitWorktreeAdapter
from pan.data.adapters.herdrmap import HerdrmapProjectMapSource
from pan.data.adapters.plannotator_inbox import ShellPlannotatorInboxAdapter
from pan.data.adapters.terminal_host import build_terminal_host
from pan.data.attachments import FileAttachmentStore, attachments_path
from pan.data.drained import FileDrainedLog, drained_log_path
from pan.data.inbox import FileInboxStore
from pan.data.reply_index import FileReplyIndex, reply_index_path
from pan.data.threadmap import FileThreadMap
from pan.frontend.gateway.agent_sessions import refresh_processing_sessions
from pan.frontend.gateway.app import BoltSlackAdapter
from pan.frontend.slack_reporter import SlackReporter
from pan.frontend.telegram.adapter import BotApiTelegramAdapter
from pan.frontend.telegram.gateway import TelegramGateway, live_tied_conversations
from pan.frontend.telegram.reporter import TelegramReporter
from pan.frontend.watcher import PeriodicSweep
from pan.utils.clock import SystemClock
from pan.utils.config import (
    AGENT_SESSION_REFRESH_INTERVAL_SECONDS,
    ATTACHMENT_PRUNE_INTERVAL_SECONDS,
    load_config,
)
from pan.utils.credentials import load_credentials, load_telegram_credentials


def build_slack_adapter(
    config: PanConfig,
    clock: Clock,
    *,
    thread_map: FileThreadMap | None = None,
    confirmations: FilePendingConfirmations | None = None,
) -> SlackAdapter:
    # Loads the Slack credentials, so it raises CredentialsError (exit 12) when they are unset.
    credentials = load_credentials(config.paths.credentials)
    return BoltSlackAdapter(
        credentials,
        config,
        FileInboxStore(config.paths.inbox),
        clock,
        thread_map=thread_map,
        confirmations=confirmations,
    )


def build_telegram_adapter(config: PanConfig) -> BotApiTelegramAdapter:
    # Loads the Telegram bot token, so it raises CredentialsError (exit 12) when it is unset.
    return BotApiTelegramAdapter(load_telegram_credentials(config.paths.credentials))


def require_telegram_config(config: PanConfig) -> TelegramConfig:
    if config.telegram is None:
        raise ConfigMissingError(
            'the config has no telegram section; add "telegram": {"owner_user_id": <your id>} '
            "(pan telegram whoami shows the id)"
        )
    return config.telegram


class RoutingReporter:
    # The Reporter the backend is given: each report goes to the reporter for the
    # conversation's source, Telegram's for a Telegram chat and Slack's for anything else (as
    # before Telegram existed). Each is opened only when a report needs it, so a Slack report
    # never loads the Telegram token, and the reverse.
    def __init__(self, open_slack: OpenReporter, open_telegram: OpenReporter) -> None:
        self._open_slack = open_slack
        self._open_telegram = open_telegram

    def report(self, conversation: Conversation, event: Event) -> str | None:
        if conversation.source is ThreadSource.TELEGRAM:
            return self._open_telegram().report(conversation, event)
        return self._open_slack().report(conversation, event)


class Wiring:
    # The adapters and stores a command works with, each built from the config the first time
    # it is used and then shared, so a command that never posts never loads the Slack or
    # Telegram credentials. Tests replace an adapter by patching the builder this module calls.
    def __init__(self, config: PanConfig) -> None:
        self.config = config
        self.clock = SystemClock()

    @cached_property
    def thread_map(self) -> FileThreadMap:
        return FileThreadMap(self.config.paths.threads, self.clock)

    @cached_property
    def terminal_host(self) -> TerminalHost:
        return build_terminal_host(self.config.terminal_host)

    @cached_property
    def slack(self) -> SlackAdapter:
        return build_slack_adapter(self.config, self.clock)

    @cached_property
    def telegram(self) -> TelegramAdapter:
        return build_telegram_adapter(self.config)

    @cached_property
    def reply_index(self) -> FileReplyIndex:
        return FileReplyIndex(reply_index_path(self.config.paths.threads))

    @cached_property
    def slack_reporter(self) -> Reporter:
        # Built (with the Slack adapter) on first use.
        return SlackReporter(self.slack, agent_sessions=self.config.slack.agent_sessions)

    @cached_property
    def telegram_reporter(self) -> Reporter:
        # Built (with the Telegram adapter) on first use.
        return TelegramReporter(self.telegram, self.reply_index, self.clock)

    def reporter_for(self, conversation: Conversation) -> Reporter:
        # The reporter for this conversation's source, built now: a command that knows its
        # conversation fails on missing credentials (exit 12) before it changes anything.
        if conversation.source is ThreadSource.TELEGRAM:
            return self.telegram_reporter
        return self.slack_reporter

    @cached_property
    def reporter(self) -> Reporter:
        # What the backend reports, shown where each conversation lives (RoutingReporter), for
        # work that learns its conversations as it goes (the hooks, the watcher's sweep).
        return RoutingReporter(lambda: self.slack_reporter, lambda: self.telegram_reporter)

    @cached_property
    def attachments(self) -> FileAttachmentStore:
        # Files sent to pan (Telegram), next to the thread map (~/.pan/attachments).
        return FileAttachmentStore(attachments_path(self.config.paths.threads))

    @cached_property
    def inbox_store(self) -> FileInboxStore:
        return FileInboxStore(self.config.paths.inbox)

    @cached_property
    def confirmations(self) -> FilePendingConfirmations:
        return FilePendingConfirmations(confirmations_path(self.config.paths.threads))

    @cached_property
    def drained_log(self) -> FileDrainedLog:
        return FileDrainedLog(drained_log_path(self.config.paths.threads))

    @cached_property
    def git(self) -> GitWorktreeAdapter:
        return ShellGitWorktreeAdapter()

    @cached_property
    def project_map_source(self) -> ProjectMapSource:
        # herdrmap's map (`herdrmap map --json`), the only source pan reads; see
        # decisions/0004-project-routing.md. Only this module imports the adapter (ruff TID251).
        return HerdrmapProjectMapSource()

    @cached_property
    def inbox_directory(self) -> InboxDirectory:
        return ShellPlannotatorInboxAdapter()

    def telegram_bot_api(self) -> BotApiTelegramAdapter:
        # The Bot API adapter itself, for what only it does (`pan telegram whoami`).
        return build_telegram_adapter(self.config)

    def run_telegram_gateway(self) -> None:  # pragma: no cover - live long polling
        # `pan telegram-gateway`: needs the config's telegram section and the bot token.
        owner = require_telegram_config(self.config)
        adapter = build_telegram_adapter(self.config)
        gateway = TelegramGateway(
            adapter,
            self.inbox_store,
            self.reply_index,
            self.clock,
            attachments=self.attachments,
            confirmations=self.confirmations,
            live_conversations=lambda: live_tied_conversations(self.thread_map),
            owner_user_id=owner.owner_user_id,
        )
        # Before polling starts, so these calls open the bot for themselves (the adapter shares
        # the polling bot only once polling runs).
        gateway.read_topic_mode()
        gateway.set_up_command_menu()
        gateway.prune_attachments()
        pruning = PeriodicSweep(gateway.prune_attachments, ATTACHMENT_PRUNE_INTERVAL_SECONDS)
        pruning.start()
        try:
            adapter.run_polling(gateway.handle_message, gateway.handle_callback)
        finally:
            pruning.cancel()

    def start_agent_session_refresh(self, slack: SlackAdapter) -> PeriodicSweep | None:
        # With slack.agent_sessions on: send Slack PROCESSING again for every working session
        # now and every AGENT_SESSION_REFRESH_INTERVAL_SECONDS after, so a long task keeps its
        # Working state (and its Stop button) past Slack's one-hour timeout. None when off.
        if not self.config.slack.agent_sessions:
            return None

        def refresh() -> None:
            refresh_processing_sessions(slack, self.thread_map)

        refresh()
        refreshing = PeriodicSweep(refresh, AGENT_SESSION_REFRESH_INTERVAL_SECONDS)
        refreshing.start()
        return refreshing

    def run_slack_gateway(self) -> None:  # pragma: no cover - live Socket Mode run
        # `pan gateway`: Socket Mode, plus the agent session refresh when it is on.
        adapter = self.gateway_slack_adapter()
        refreshing = self.start_agent_session_refresh(adapter)
        try:
            adapter.start()
        finally:
            if refreshing is not None:
                refreshing.cancel()

    def gateway_slack_adapter(self) -> SlackAdapter:
        # Only the gateway's adapter reads the thread map (to forward follow-ups in tied threads)
        # and the open questions (to take a tap on a question's button).
        return build_slack_adapter(
            self.config, self.clock, thread_map=self.thread_map, confirmations=self.confirmations
        )


def load_wiring() -> Wiring:
    return Wiring(load_config())
