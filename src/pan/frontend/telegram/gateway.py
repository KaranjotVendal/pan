from __future__ import annotations

import re
from collections.abc import Callable

from pan.core.errors import TelegramFileTooBigError, TelegramPostError
from pan.core.models import Conversation, InboxItem, ThreadSource, WorkerStatus
from pan.core.seams import (
    AttachmentStore,
    Clock,
    InboxStore,
    ReplyIndex,
    TelegramAdapter,
    ThreadMap,
)
from pan.frontend.help import HelpRequest, parse_help_request, render_cli_help
from pan.frontend.telegram.adapter import (
    IncomingAttachment,
    IncomingTelegramMessage,
    TelegramMessageKind,
)
from pan.frontend.telegram.render import (
    ATTACHED_FILE_LINE,
    DOWNLOAD_FAILED_REPLY,
    NEW_COMMAND_WITHOUT_REQUEST_REPLY,
    OVERSIZE_REPLY,
    UNSUPPORTED_MEDIA_REPLY,
    message_parts,
)
from pan.utils.config import (
    TELEGRAM_ATTACHMENT_MAX_BYTES,
    TELEGRAM_COMMANDS,
    TELEGRAM_DIRECTIVE_FLAGS_FOOTER,
)
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# The only kind of chat pan takes messages in: the owner's private chat with pan's bot.
_PRIVATE_CHAT = "private"
# Telegram's own commands for help: /start opens every new chat with a bot.
_HELP_COMMANDS = frozenset({"/start", "/help"})
# Files pan downloads and passes on: a photo or a document, up to TELEGRAM_ATTACHMENT_MAX_BYTES.
_ATTACHMENT_KINDS = frozenset({TelegramMessageKind.PHOTO, TelegramMessageKind.DOCUMENT})
# Media pan cannot take yet; each gets UNSUPPORTED_MEDIA_REPLY. Any other kind is dropped.
_UNSUPPORTED_KINDS = frozenset(
    {
        TelegramMessageKind.VOICE,
        TelegramMessageKind.AUDIO,
        TelegramMessageKind.VIDEO,
        TelegramMessageKind.STICKER,
    }
)
# Inbox item ids from Telegram, apart from Slack event ids and pan share items.
INBOX_ID_PREFIX = "telegram-"
# The name a person may type before a request out of Slack habit, besides the bot's username.
_PAN_NAME = "pan"


def without_leading_mention(text: str, bot_username: str | None) -> str:
    # `@pan done --discard` (or `@<bot username>`, any letter case, with a `,` or `:` after
    # it) as `done --discard`, so the gates read the request the person meant. A longer name
    # (`@panda`) or a mention later in the text is kept.
    names = [re.escape(_PAN_NAME)]
    if bot_username:
        names.append(re.escape(bot_username))
    mention = re.compile(rf"^\s*@(?:{'|'.join(names)})(?![\w@])[\s,:]*", re.IGNORECASE)
    return mention.sub("", text, count=1).strip()


# A plain message that starts a new request instead of continuing the latest one: `new:` as
# in Slack's `@pan new: <text>`, any letter case and spacing.
_NEW_REQUEST = re.compile(r"^new\s*:", re.IGNORECASE)


def starts_new_request(text: str) -> bool:
    return _NEW_REQUEST.match(text) is not None


# A command from the bot's menu at the start of a message: `/check`, also as `/check@<bot
# username>`, any letter case, then whitespace or the end.
_MENU_COMMAND = re.compile(r"^/(?P<name>[a-z]+)(?:@(?P<addressed>\w+))?(?=\s|$)\s*", re.IGNORECASE)
# The words each menu command stands for (TELEGRAM_COMMANDS); /help is answered as help.
_MENU_COMMAND_WORDS = {"new": "new:", "check": "check", "done": "done", "sessions": "sessions"}
_NEW_REQUEST_WORDS = _MENU_COMMAND_WORDS["new"]


def menu_command(text: str, bot_username: str | None) -> tuple[str, str] | None:
    # A leading menu command as (the words it stands for, the rest of the text as typed); None
    # for any other text, an unknown command, or one addressed to another bot.
    match = _MENU_COMMAND.match(text)
    if match is None:
        return None
    words = _MENU_COMMAND_WORDS.get(match["name"].lower())
    if words is None:
        return None
    addressed = match["addressed"]
    if addressed is not None and (
        bot_username is None or addressed.lower() != bot_username.lower()
    ):
        return None
    return words, text[match.end() :]


def menu_command_as_words(text: str, bot_username: str | None) -> str:
    # `/check` as `check`, `/new fix x` as `new: fix x`, `/done --discard` as `done --discard`,
    # so the orchestrator and the gates see what the person would have typed. Anything else is
    # kept as it is.
    command = menu_command(text, bot_username)
    if command is None:
        return text
    words, rest = command
    return f"{words} {rest}" if rest else words


# A record in one of these states has no live session, so its request's files may be pruned.
_ENDED_STATUSES = frozenset({WorkerStatus.DONE, WorkerStatus.FAILED})


def live_tied_conversations(thread_map: ThreadMap) -> list[Conversation]:
    # The conversations still tied to a session that has not ended (read only).
    return [
        record.conversation
        for record in thread_map.records()
        if record.tied and record.status not in _ENDED_STATUSES
    ]


def telegram_help_request(text: str) -> HelpRequest | None:
    # `help`, `help relay`, `relay --help` as in Slack, and Telegram's `/help` and `/start`
    # (also as `/help@pan_bot`), each with at most one command name after it.
    words = text.split()
    if words and words[0].lower().split("@", 1)[0] in _HELP_COMMANDS:
        return parse_help_request(" ".join(["help", *words[1:]]))
    return parse_help_request(text)


class TelegramGateway:
    # What `pan telegram-gateway` does with each message, as dumb as the Slack gateway: it
    # checks who sent it, acknowledges it with the eyes reaction and appends it to the inbox,
    # never deciding what it means. Only the owner's messages in their private chat with pan's
    # bot are taken; anyone else's, a group's, a bot's and pan's own are dropped silently (one
    # log line, no value). Help is the one message it answers itself. A reply joins the request
    # its parent belongs to (the reply index); a parent the index does not know becomes the
    # root. Every message is addressed to pan, so every item counts as mentioned.
    def __init__(
        self,
        adapter: TelegramAdapter,
        inbox: InboxStore,
        reply_index: ReplyIndex,
        clock: Clock,
        *,
        attachments: AttachmentStore,
        live_conversations: Callable[[], list[Conversation]],
        owner_user_id: int,
    ) -> None:
        self._adapter = adapter
        self._inbox = inbox
        self._reply_index = reply_index
        self._clock = clock
        self._attachments = attachments
        self._live_conversations = live_conversations
        self._owner_user_id = owner_user_id

    def prune_attachments(self) -> None:
        # At start and then every ATTACHMENT_PRUNE_INTERVAL_SECONDS: delete attachment folders
        # past their retention, except those of requests still tied to a live session. A
        # failure is logged only.
        try:
            self._attachments.prune(self._clock.now(), keep=self._live_conversations())
        except OSError as e:
            logger.warning(f"telegram gateway could not prune attachments: {type(e).__name__}")

    def set_up_command_menu(self) -> None:
        # At start: the bot's commands (TELEGRAM_COMMANDS) in the owner's private chat only, and
        # its menu button showing them (a private chat's id is its user's id). A failure is
        # logged only: the commands still work when typed.
        try:
            self._adapter.set_chat_commands(self._owner_user_id, TELEGRAM_COMMANDS)
            self._adapter.show_commands_menu(self._owner_user_id)
        except TelegramPostError as e:
            logger.warning(f"telegram gateway could not set the command menu: {e}")
            return
        logger.info("telegram gateway set the command menu")

    def handle_message(self, message: IncomingTelegramMessage) -> None:
        if self._is_echo(message):
            logger.info(f"telegram gateway dropped pan's own message update={message.update_id}")
            return
        if message.sender_id != self._owner_user_id or message.chat_type != _PRIVATE_CHAT:
            logger.warning(
                f"telegram gateway dropped a message not from the owner's private chat "
                f"update={message.update_id}"
            )
            return
        if message.kind is TelegramMessageKind.TEXT and message.text is not None:
            self._handle_text(message, message.text)
        elif message.kind in _ATTACHMENT_KINDS and message.attachment is not None:
            self._handle_attachment(message, message.attachment)
        elif message.kind in _UNSUPPORTED_KINDS:
            self._reply(message, UNSUPPORTED_MEDIA_REPLY)
            logger.info(
                f"telegram gateway answered unsupported media update={message.update_id} "
                f"kind={message.kind}"
            )
        else:
            logger.info(
                f"telegram gateway ignored a message update={message.update_id} kind={message.kind}"
            )

    def _is_echo(self, message: IncomingTelegramMessage) -> bool:
        if message.sender_is_bot or message.sender_is_pan:
            return True
        sent = self._reply_index.lookup(
            ThreadSource.TELEGRAM, self._place(message), str(message.message_id)
        )
        return sent is not None and sent.sent_by_pan

    def _handle_text(self, message: IncomingTelegramMessage, typed_text: str) -> None:
        text = without_leading_mention(typed_text, message.bot_username)
        if menu_command(text, message.bot_username) == (_NEW_REQUEST_WORDS, ""):
            # /new with no request: a hint, and nothing for the orchestrator.
            self._reply(message, NEW_COMMAND_WITHOUT_REQUEST_REPLY)
            logger.info(f"telegram gateway answered an empty /new update={message.update_id}")
            return
        text = menu_command_as_words(text, message.bot_username)
        help_request = telegram_help_request(text)
        if help_request is not None:
            # The single exception to "the gateway is dumb", as in Slack: help is read-only and
            # answered at once. No reaction: the reply is the acknowledgement.
            self._reply(
                message,
                render_cli_help(help_request.command, footer=TELEGRAM_DIRECTIVE_FLAGS_FOOTER),
            )
            logger.info(
                f"telegram gateway answered help update={message.update_id} "
                f"named={help_request.command is not None}"
            )
            return
        root_id, is_thread_reply = self._root_of(message, text)
        conversation = Conversation.telegram(root_id, message.chat_id)
        self._accept(message, conversation, text, is_thread_reply=is_thread_reply)

    def _handle_attachment(
        self, message: IncomingTelegramMessage, attachment: IncomingAttachment
    ) -> None:
        # A photo or document: downloaded into the request's attachments folder, and the item
        # is the caption (or nothing), then one "Attached file: <path>" line. Too big, or a
        # failed download: one reply, and no item. Only sizes and kinds are logged.
        if (
            attachment.file_size is not None
            and attachment.file_size > TELEGRAM_ATTACHMENT_MAX_BYTES
        ):
            self._reply(message, OVERSIZE_REPLY)
            logger.info(
                f"telegram gateway refused a file over the limit update={message.update_id} "
                f"size={attachment.file_size}"
            )
            return
        caption = menu_command_as_words(
            without_leading_mention(message.caption or "", message.bot_username),
            message.bot_username,
        )
        root_id, is_thread_reply = self._root_of(message, caption)
        conversation = Conversation.telegram(root_id, message.chat_id)
        path = None
        try:
            path = self._attachments.new_file(conversation, attachment.file_name)
            self._adapter.download_file(attachment.file_id, path)
        except (TelegramPostError, OSError) as e:
            if path is not None:
                self._attachments.discard(path)
            too_big = isinstance(e, TelegramFileTooBigError)
            self._reply(message, OVERSIZE_REPLY if too_big else DOWNLOAD_FAILED_REPLY)
            logger.warning(
                f"telegram gateway could not download a file update={message.update_id} "
                f"kind={message.kind}: {type(e).__name__}"
            )
            return
        logger.info(
            f"telegram gateway downloaded a file update={message.update_id} kind={message.kind} "
            f"size={attachment.file_size}"
        )
        lines = [caption] if caption else []
        lines.append(ATTACHED_FILE_LINE.format(path=path))
        self._accept(message, conversation, "\n".join(lines), is_thread_reply=is_thread_reply)

    def _accept(
        self,
        message: IncomingTelegramMessage,
        conversation: Conversation,
        text: str,
        *,
        is_thread_reply: bool,
    ) -> None:
        # The eyes reaction, the reply index entry and the inbox item.
        try:
            self._adapter.add_reaction(message.chat_id, message.message_id)
        except TelegramPostError as e:
            # The acknowledgement is lost, never the message.
            logger.warning(f"telegram gateway reaction failed update={message.update_id}: {e}")
        try:
            self._reply_index.record(
                conversation, str(message.message_id), sent_by_pan=False, now=self._clock.now()
            )
        except OSError as e:
            logger.warning(
                f"reply index not written update={message.update_id}: {type(e).__name__}"
            )
        self._inbox.append(
            InboxItem(
                id=f"{INBOX_ID_PREFIX}{message.update_id}",
                author=str(message.sender_id),
                conversation=conversation,
                is_thread_reply=is_thread_reply,
                raw_text=text,
                received_at=self._clock.now(),
                mentioned=True,
            )
        )
        logger.info(
            f"telegram gateway appended update={message.update_id} conversation={conversation.key}"
        )

    def _root_of(self, message: IncomingTelegramMessage, text: str) -> tuple[str, bool]:
        # The request the message belongs to, and whether it continues one (a thread reply).
        # A reply's root is its parent's, and a parent the index does not know (expired, or
        # the index was lost) is the root itself. A plain message continues the chat's latest
        # request, unless it says `new:` or the chat has none: then it is its own root.
        place = self._place(message)
        if message.reply_to_message_id is not None:
            parent_id = str(message.reply_to_message_id)
            parent = self._reply_index.lookup(ThreadSource.TELEGRAM, place, parent_id)
            return (parent.root_id if parent is not None else parent_id), True
        if not starts_new_request(text):
            latest_root = self._reply_index.latest_root(ThreadSource.TELEGRAM, place)
            if latest_root is not None:
                return latest_root, True
        return str(message.message_id), False

    def _place(self, message: IncomingTelegramMessage) -> str:
        return Conversation.telegram(str(message.message_id), message.chat_id).place or ""

    def _reply(self, message: IncomingTelegramMessage, text: str) -> None:
        # A reply outside any request (help, text only): not recorded in the reply index, so a
        # reply to it starts a request of its own. A failure is logged and dropped.
        try:
            for part in message_parts(text):
                self._adapter.send_message(message.chat_id, part, reply_to=message.message_id)
        except TelegramPostError as e:
            logger.warning(f"telegram gateway reply failed update={message.update_id}: {e}")
