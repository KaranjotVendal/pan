from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Any

from pydantic import ValidationError
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from pan.core.errors import (
    SlackMarkdownRejectedError,
    SlackPostError,
    UnauthorizedSenderError,
)
from pan.core.models import (
    AgentSessionStatus,
    Conversation,
    InboxItem,
    PanConfig,
    SlackCredentials,
)
from pan.core.seams import Clock, InboxStore, PendingConfirmations, ThreadMap
from pan.frontend.gateway.auth import auth_check, is_authorized
from pan.frontend.gateway.choice_taps import ChoiceTap, SlackChoiceTaps
from pan.frontend.gateway.slack_post import slack_post
from pan.frontend.help import parse_help_request, render_cli_help
from pan.frontend.slack_format import redact_block_paths, redact_paths
from pan.frontend.slack_render import CHOICE_DATA_PREFIX
from pan.utils.config import CODE_FENCE
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

_EYES = "eyes"
# Slack's agent session status method (not wrapped by slack_sdk yet, so called by name).
_SET_SESSION_STATUS_METHOD = "agents.sessions.setStatus"
# The event Slack sends when someone presses Stop on pan's agent session in a thread, and the
# word the gateway writes to the inbox for it: the orchestrator reads it like a typed one.
_SESSION_STOPPED_EVENT = "agent_session_stopped"
INTERRUPT_TEXT = "interrupt"
# Message subtypes that are still a person's reply: one with an attachment, and one also sent
# to the channel. Every other subtype (edits, deletes, joins, ...) is not a new message.
_FORWARDED_SUBTYPES = frozenset({"file_share", "thread_broadcast"})
# How many threads the gateway remembers accepting an @pan mention in (oldest dropped first).
_MENTIONED_THREADS_LIMIT = 500
_MARKDOWN_BLOCK_TYPE = "markdown"
# Slack error codes that mean the markdown block itself was refused (invalid_blocks,
# invalid_blocks_format, too_many_blocks, msg_too_long, ...), not the post as a whole.
_BLOCK_REJECTION_MARKERS = ("block", "too_long")
# Events the app subscribes to (slack/manifest.yaml) that pan does not use yet. The gateway
# acknowledges them and does nothing, so Bolt does not log them as unhandled and Slack does not
# send them again.
IGNORED_EVENT_TYPES = ("app_home_opened", "app_context_changed", "agent_session_title_changed")


def _slack_error_code(error: SlackApiError) -> str:
    response = getattr(error, "response", None)
    code = response.get("error") if response is not None else None
    return code if isinstance(code, str) else ""


def _is_block_rejection(error_code: str) -> bool:
    return any(marker in error_code for marker in _BLOCK_REJECTION_MARKERS)


def acknowledge_ignored_event(event: dict[str, Any]) -> None:
    # An event pan subscribes to but does not use yet: acknowledged (Bolt acks once the
    # listener returns) and dropped, with only its type logged.
    logger.debug(f"gateway ignored event type={event.get('type', '')}")


# The action ids of the buttons under pan's question (`pan:<choice>`, slack_render).
_CHOICE_ACTION_ID = re.compile(rf"^{re.escape(CHOICE_DATA_PREFIX)}")


def _text_of(mapping: Any, key: str) -> str:
    value = mapping.get(key) if isinstance(mapping, dict) else None
    return value if isinstance(value, str) else ""


def choice_tap_from_body(body: dict[str, Any]) -> ChoiceTap:
    # A block_actions payload as the fields the gateway checks; a field Slack left out reads
    # as empty (and the tap is then dropped or refused).
    message = body.get("message")
    message = message if isinstance(message, dict) else {}
    actions = body.get("actions")
    action = actions[0] if isinstance(actions, list) and actions else {}
    blocks = message.get("blocks")
    thread_ts = _text_of(message, "thread_ts")
    return ChoiceTap(
        user=_text_of(body.get("user"), "id"),
        channel=_text_of(body.get("channel"), "id"),
        message_ts=_text_of(message, "ts"),
        thread_ts=thread_ts or None,
        from_bot=bool(_text_of(message, "bot_id")),
        action_ts=_text_of(action, "action_ts"),
        value=_text_of(action, "value") or None,
        block_id=_text_of(action, "block_id") or None,
        question_blocks=[block for block in blocks if isinstance(block, dict)]
        if isinstance(blocks, list)
        else [],
        question_text=_text_of(message, "text"),
    )


class BoltSlackAdapter:
    def __init__(
        self,
        credentials: SlackCredentials,
        config: PanConfig,
        inbox_store: InboxStore,
        clock: Clock,
        *,
        web_client: WebClient | None = None,
        thread_map: ThreadMap | None = None,
        confirmations: PendingConfirmations | None = None,
    ) -> None:
        self._config = config
        # Only the gateway's message handler reads the thread map, to tell a follow-up in a
        # thread pan is already working in from an unrelated reply. An adapter built
        # without one (the posting-only commands) forwards no untagged reply.
        self._thread_map = thread_map
        # Threads (channel, thread_ts) this gateway accepted an @pan mention in. A follow-up
        # sent right after the mention, before the orchestrator ties the thread (tens of
        # seconds), is forwarded through this set. In memory only: after a restart the set
        # is empty and the tie alone decides. Bolt runs handlers on worker threads, so a lock
        # guards it.
        self._mentioned_threads: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._mentioned_threads_lock = threading.Lock()
        self._inbox = inbox_store
        self._clock = clock
        self._app_token = credentials.app_token
        # The single Slack-client construction point — the only place outside
        # credentials.py that reads a token's secret value (BR-3).
        self._client = (
            web_client
            if web_client is not None
            else WebClient(token=credentials.bot_token.get_secret_value())
        )
        # Only the gateway's adapter takes taps on pan's question; it reads the open question
        # from the confirmations store. An adapter built without one ignores taps.
        self._choice_taps = (
            SlackChoiceTaps(self, inbox_store, confirmations, clock, config.users)
            if confirmations is not None
            else None
        )

    def add_reaction(self, channel: str, ts: str, name: str) -> None:
        try:
            self._client.reactions_add(channel=channel, timestamp=ts, name=name)
        except SlackApiError as error:
            raise SlackPostError(f"failed to add reaction in channel {channel}") from error

    # Every public post and edit has local paths cut to their last part (redact_paths), so a
    # session's answer never shows the machine's folders in a channel. post_ephemeral is left
    # as is: only the requester sees it, and its details deliberately name the worktree.
    def post_message(self, channel: str, thread_ts: str, text: str) -> None:
        try:
            self._client.chat_postMessage(
                channel=channel, thread_ts=thread_ts, text=redact_paths(text)
            )
        except SlackApiError as error:
            raise SlackPostError(f"failed to post message to thread {thread_ts}") from error

    def post_blocks(
        self, channel: str, thread_ts: str, blocks: list[dict[str, Any]], text: str
    ) -> str:
        try:
            response = self._client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                blocks=redact_block_paths(blocks),
                text=redact_paths(text),
            )
        except SlackApiError as error:
            raise SlackPostError(f"failed to post blocks to thread {thread_ts}") from error
        message_ts = response.get("ts")
        if not isinstance(message_ts, str) or not message_ts:
            raise SlackPostError(f"Slack returned no message ts for thread {thread_ts}")
        return message_ts

    def post_markdown(self, channel: str, thread_ts: str, markdown: str, fallback: str) -> None:
        # The markdown is sent as the session wrote it, with local paths cut first (markdown
        # links `[label](/Users/...)` included). An error naming the blocks or the length means
        # Slack refused the block itself, so the caller can post the text the old way.
        blocks = [{"type": _MARKDOWN_BLOCK_TYPE, "text": redact_paths(markdown)}]
        try:
            self._client.chat_postMessage(
                channel=channel, thread_ts=thread_ts, blocks=blocks, text=redact_paths(fallback)
            )
        except SlackApiError as error:
            error_code = _slack_error_code(error)
            if _is_block_rejection(error_code):
                raise SlackMarkdownRejectedError(
                    f"Slack refused the markdown block in thread {thread_ts}: {error_code}"
                ) from error
            raise SlackPostError(f"failed to post markdown to thread {thread_ts}") from error

    def update_message(
        self, channel: str, ts: str, blocks: list[dict[str, Any]], text: str
    ) -> None:
        try:
            self._client.chat_update(
                channel=channel, ts=ts, blocks=redact_block_paths(blocks), text=redact_paths(text)
            )
        except SlackApiError as error:
            raise SlackPostError(f"failed to update message {ts}") from error

    def post_ephemeral(self, channel: str, thread_ts: str, user: str, text: str) -> None:
        try:
            self._client.chat_postEphemeral(
                channel=channel, thread_ts=thread_ts, user=user, text=text
            )
        except SlackApiError as error:
            raise SlackPostError(f"failed to post ephemeral to thread {thread_ts}") from error

    def permalink(self, channel: str, ts: str) -> str | None:
        # Best effort: a message without a link is still listed, so a failure is only logged.
        # Any failure, an API error or a transport one (timeout, connection reset), only loses
        # the link, never the reply it would go in.
        try:
            response = self._client.chat_getPermalink(channel=channel, message_ts=ts)
        except Exception as e:  # noqa: BLE001 - best effort: a lost link must not lose the reply
            logger.warning(
                f"permalink unavailable channel={channel} ts={ts}: {type(e).__name__}: {e}"
            )
            return None
        link = response.get("permalink")
        if not isinstance(link, str) or not link:
            logger.warning(f"Slack returned no permalink channel={channel} ts={ts}")
            return None
        return link

    def set_session_status(self, channel: str, thread_ts: str, status: AgentSessionStatus) -> None:
        # Any failure, an API error or a transport one, is a SlackPostError: the caller treats
        # the session status as best effort.
        try:
            self._client.api_call(
                _SET_SESSION_STATUS_METHOD,
                json={"channel_id": channel, "thread_ts": thread_ts, "status": status.value},
            )
        except Exception as error:
            raise SlackPostError(
                f"failed to set the agent session status in thread {thread_ts}: "
                f"{type(error).__name__}"
            ) from error

    def handle_session_stopped(self, event: dict[str, Any], event_id: str) -> None:
        # Slack's Stop button on pan's agent session (agent_session_stopped, acked by Bolt).
        # Like a typed reply: a sender the allowlist refuses is dropped silently, and only a
        # thread tied in the thread map counts. It becomes the inbox item `interrupt`, from
        # the person who pressed it; the orchestrator decides what it means. No :eyes:, as
        # there is no message to react to.
        slack_user = _text_of(event, "user")
        channel = _text_of(event, "channel")
        thread_ts = _text_of(event, "thread_ts")
        try:
            auth_check(slack_user, channel, self._config.users)
        except UnauthorizedSenderError:
            logger.warning(f"dropped unauthorized stop id={event_id} channel={channel}")
            return
        if not thread_ts or not self._is_tied_thread(channel, thread_ts):
            logger.info(f"gateway ignored a stop in an untied thread id={event_id}")
            return
        self._inbox.append(
            InboxItem(
                id=event_id,
                author=slack_user,
                conversation=Conversation.slack(thread_ts, channel),
                is_thread_reply=True,
                raw_text=INTERRUPT_TEXT,
                received_at=self._clock.now(),
                mentioned=True,
            )
        )
        logger.info(f"gateway appended a stop id={event_id} channel={channel}")

    def handle_event(self, event: dict[str, Any], event_id: str) -> None:
        slack_user = event.get("user", "")
        channel = event.get("channel", "")

        try:
            auth_check(slack_user, channel, self._config.users)
        except UnauthorizedSenderError:
            # Dropped: a denied sender never reaches the inbox (INV-1). No :eyes:.
            logger.warning(f"dropped unauthorized event id={event_id} channel={channel}")
            return

        message_ts = event.get("ts", "")
        thread_ts_value = event.get("thread_ts")
        # A top-level app-mention has no thread_ts, so the thread is rooted at the
        # message ts; a reply carries the parent thread_ts.
        thread_ts = thread_ts_value or message_ts

        raw_text = event.get("text", "")
        help_request = parse_help_request(raw_text)
        if help_request is not None:
            # The SINGLE, deliberately narrow exception to INV-1 ("the gateway is dumb"): help
            # is answered here, before the inbox/watcher/orchestrator, because it is read-only,
            # spawns nothing and mutates no state — and instant help is the entire point. Do NOT
            # widen this to other event types; anything beyond a pure read belongs in the
            # orchestrator. No :eyes: either: the reply itself IS the acknowledgement.
            fenced_help = f"{CODE_FENCE}\n{render_cli_help(help_request.command)}\n{CODE_FENCE}"
            # Posted through the one egress (INV-4), so it runs through to_slack_mrkdwn like
            # every other message (a fence passes through verbatim, keeping the columns).
            slack_post(self, Conversation.slack(thread_ts, channel), fenced_help)
            # Value-free (INV-9): the requested name is Slack-supplied text, so only whether
            # one was given is logged here — help.py logs the sanitized name when it misses.
            named = help_request.command is not None
            logger.info(f"gateway answered help id={event_id} named={named}")
            return

        # Only the app_mention handler's events mention the bot; a forwarded reply does not.
        is_mention = event.get("type") == "app_mention"

        # Fast :eyes: ack, ordered BEFORE the append so the sender sees acknowledgement
        # immediately and before any downstream work (INV-1).
        self.add_reaction(channel, message_ts, _EYES)

        item = InboxItem(
            id=event_id,
            author=slack_user,
            conversation=Conversation.slack(thread_ts, channel),
            is_thread_reply=thread_ts_value is not None,
            raw_text=raw_text,
            received_at=self._clock.now(),
            mentioned=is_mention,
        )
        self._inbox.append(item)
        logger.info(f"gateway appended event id={event_id} channel={channel}")
        if is_mention:
            self._remember_mentioned_thread(channel, thread_ts)

    def _remember_mentioned_thread(self, channel: str, thread_ts: str) -> None:
        with self._mentioned_threads_lock:
            self._mentioned_threads[(channel, thread_ts)] = None
            self._mentioned_threads.move_to_end((channel, thread_ts))
            while len(self._mentioned_threads) > _MENTIONED_THREADS_LIMIT:
                self._mentioned_threads.popitem(last=False)

    def _was_mentioned_in(self, channel: str, thread_ts: str) -> bool:
        with self._mentioned_threads_lock:
            return (channel, thread_ts) in self._mentioned_threads

    def should_forward_message(self, event: dict[str, Any], bot_user_id: str | None) -> bool:
        # The gateway stays dumb but must not double-append, and must not pick up
        # unrelated chatter: a message event is forwarded only when it is an allowed
        # person's thread reply that does NOT mention the bot, in a thread pan is working
        # in — tied in the thread map, or one this gateway just accepted an @pan mention in
        # and the orchestrator has not tied yet. A bot's own post (bot_id) and an
        # edit/system message (any subtype but file_share and thread_broadcast) are ignored;
        # a top-level (non-thread) message is ignored; a sender the allowlist refuses is
        # ignored; a reply in any other thread (unknown, or untied by done, forget, a move
        # to another session or a failed start) is ignored, so starting work there still
        # needs an @pan mention; and a message that mentions the bot is left to the
        # app_mention handler — Slack delivers an in-thread mention as BOTH an app_mention
        # and a message with distinct event ids, so forwarding both would append the same
        # request twice. The cheap checks run first; the thread map is read last.
        mentions_bot = bot_user_id is not None and f"<@{bot_user_id}>" in event.get("text", "")
        subtype = event.get("subtype")
        thread_ts = event.get("thread_ts")
        channel = event.get("channel", "")
        if (
            event.get("bot_id") is not None
            or (subtype is not None and subtype not in _FORWARDED_SUBTYPES)
            or thread_ts is None
            or mentions_bot
            or not is_authorized(event.get("user", ""), channel, self._config.users)
        ):
            return False
        if self._was_mentioned_in(channel, thread_ts) or self._is_tied_thread(channel, thread_ts):
            return True
        logger.debug(
            f"gateway ignored untagged reply in untied thread={thread_ts} channel={channel}"
        )
        return False

    def _is_tied_thread(self, channel: str, thread_ts: str) -> bool:
        # A lookup returns the Slack thread's tied record when it has one, so the thread is
        # tied exactly when that record is, for this Slack channel. An X post with the same id
        # is another conversation and never matches.
        if self._thread_map is None:
            return False
        conversation = Conversation.slack(thread_ts, channel)
        try:
            record = self._thread_map.get(conversation)
        except (OSError, ValueError, ValidationError) as e:
            # An unreadable thread map must not take the gateway down, and a reply we cannot
            # place is safer dropped than forwarded: forwarding could start a session in a
            # stranger's thread, while a dropped follow-up can be resent with @pan.
            logger.warning(
                f"gateway could not read the thread map thread={thread_ts} "
                f"channel={channel}: {type(e).__name__}"
            )
            return False
        return record is not None and record.tied and record.conversation == conversation

    def handle_choice_tap(self, body: dict[str, Any]) -> None:
        # A tap on a button under pan's question (a block_actions payload), after Bolt acked it.
        if self._choice_taps is None:
            logger.warning("gateway ignored a tap: no confirmations store")
            return
        self._choice_taps.handle(choice_tap_from_body(body))

    def start(self) -> None:  # pragma: no cover - live Socket Mode run, not unit-tested
        from slack_bolt import App
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        app = App(client=self._client)
        self.register_listeners(app, self._client.auth_test().get("user_id"))
        handler = SocketModeHandler(app, self._app_token.get_secret_value())
        logger.info("gateway starting socket mode")
        handler.start()

    def register_listeners(self, app: Any, bot_user_id: str | None) -> None:
        # Bolt listeners on `app` (a slack_bolt App): mentions and messages go to the inbox
        # rules above, a Stop click to handle_session_stopped; the subscribed events pan does not use yet are acknowledged and dropped;
        # a tap on a button under pan's question goes to handle_choice_tap.
        @app.event("app_mention")
        def _on_app_mention(event: dict[str, Any], body: dict[str, Any]) -> None:
            self.handle_event(event, body.get("event_id", ""))

        @app.event("message")
        def _on_message(event: dict[str, Any], body: dict[str, Any]) -> None:
            if self.should_forward_message(event, bot_user_id):
                self.handle_event(event, body.get("event_id", ""))

        @app.event(_SESSION_STOPPED_EVENT)
        def _on_session_stopped(event: dict[str, Any], body: dict[str, Any]) -> None:
            self.handle_session_stopped(event, body.get("event_id", ""))

        for event_type in IGNORED_EVENT_TYPES:
            app.event(event_type)(acknowledge_ignored_event)

        @app.action(_CHOICE_ACTION_ID)
        def _on_choice_tap(ack: Any, body: dict[str, Any]) -> None:
            # Acked first, well inside Slack's 3 seconds; the tap is handled after.
            ack()
            self.handle_choice_tap(body)
