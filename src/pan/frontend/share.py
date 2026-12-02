from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel

from pan.core.errors import (
    InboxError,
    InvalidShareError,
    ShareNotConfiguredError,
    ShareNotQueuedError,
    SlackPostError,
    UnauthorizedSenderError,
)
from pan.core.models import Conversation, InboxItem, PanConfig, ShareConfig
from pan.core.seams import Clock, IdGen, InboxStore, SlackAdapter
from pan.frontend.gateway.auth import is_authorized
from pan.frontend.gateway.slack_post import slack_post, slack_post_new_thread
from pan.utils.config import SHARE_NOTE_MAX_LENGTH, SHARE_STDIN_MAX_BYTES, SHARE_URL_MAX_LENGTH
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

SHARED_FROM_PHONE = "Shared from phone"
# Inbox ids of shared links start with this, so a log line shows where an item came from.
SHARE_ITEM_ID_PREFIX = "share-"
_HTTPS_PREFIX = "https://"
# Characters that would end or split the Slack link the URL is posted as (`<url>`), open a code
# span around it, or start a Markdown link inside it. A real link carries them percent-encoded.
_URL_FORBIDDEN_CHARACTERS = frozenset("<>|`[]")
# What pan says in the thread when it posted a share but could not queue the request.
SHARE_NOT_QUEUED_REPLY = "I couldn't queue this request. Mention @pan in this thread to try again."


class SharedLink(BaseModel, frozen=True):
    # A link shared from the person's phone and their optional note about it ("" for none).
    url: str
    note: str = ""


def parse_share_stdin(raw_stdin: bytes) -> SharedLink:
    """The link and note from `pan share --stdin`: the first non-blank line is the URL, every
    later line (each stripped, blank lines at either end dropped) the note. InvalidShareError
    for more than SHARE_STDIN_MAX_BYTES, text that is not UTF-8, or no link."""
    if len(raw_stdin) > SHARE_STDIN_MAX_BYTES:
        raise InvalidShareError(f"more than {SHARE_STDIN_MAX_BYTES} bytes on stdin")
    try:
        text = raw_stdin.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InvalidShareError("stdin is not UTF-8 text") from error
    lines = text.splitlines()
    link_index = next((idx for idx, line in enumerate(lines) if line.strip()), None)
    if link_index is None:
        raise InvalidShareError("no link on stdin")
    return shared_link(lines[link_index].strip(), "\n".join(lines[link_index + 1 :]))


def shared_link(url: str, note: str | None) -> SharedLink:
    """A checked SharedLink: one https URL with a host, no whitespace or control characters,
    at most SHARE_URL_MAX_LENGTH characters, and a note of at most SHARE_NOTE_MAX_LENGTH once
    its lines are stripped. Anything else raises InvalidShareError."""
    _require_https_url(url)
    cleaned_note = _clean_note(note or "")
    if len(cleaned_note) > SHARE_NOTE_MAX_LENGTH:
        raise InvalidShareError(f"the note is longer than {SHARE_NOTE_MAX_LENGTH} characters")
    return SharedLink(url=url, note=cleaned_note)


def _clean_note(note: str) -> str:
    return "\n".join(line.strip() for line in note.splitlines()).strip()


def _require_https_url(url: str) -> None:
    if len(url) > SHARE_URL_MAX_LENGTH:
        raise InvalidShareError(f"the link is longer than {SHARE_URL_MAX_LENGTH} characters")
    refused_character = next(
        (
            character
            for character in url
            if character.isspace()
            or not character.isprintable()
            or character in _URL_FORBIDDEN_CHARACTERS
        ),
        None,
    )
    if refused_character is not None:
        raise InvalidShareError(
            f"the link has a character pan does not accept: {refused_character!r}"
        )
    if not url.lower().startswith(_HTTPS_PREFIX):
        raise InvalidShareError("the link must start with https://")
    try:
        host = urlsplit(url).hostname
    except ValueError as error:
        raise InvalidShareError("the link is not a valid URL") from error
    if not host:
        raise InvalidShareError("the link has no host")


def share_target(config: PanConfig) -> ShareConfig:
    """The configured share channel and author. ShareNotConfiguredError without a `share`
    section; UnauthorizedSenderError when the allowlist (`users`) does not allow the author in
    that channel, the same check the gateway makes on a Slack message."""
    share = config.share
    if share is None:
        raise ShareNotConfiguredError(
            "the config has no share section (share.channel and share.author)"
        )
    if not is_authorized(share.author, share.channel, config.users):
        logger.warning(f"share refused: share.author is not allowed in channel {share.channel}")
        raise UnauthorizedSenderError(
            f"share.author is not allowed in channel {share.channel} by users"
        )
    return share


def share_link(
    *,
    link: SharedLink,
    share: ShareConfig,
    slack: SlackAdapter,
    inbox_store: InboxStore,
    clock: Clock,
    id_gen: IdGen,
) -> Conversation:
    """Post the link as a new message in the share channel and queue it in pan's inbox as the
    author's @pan request in that message's thread, the same item the gateway writes for a
    mention. (The gateway also remembers a thread it saw a mention in, so it forwards replies
    there without @pan; pan share cannot tell it, so until the thread is tied, replies need
    @pan.) Returns the thread. A failed post (SlackPostError) queues nothing. When the post
    worked but the request cannot be queued, pan says so in the thread (if it can) and raises
    ShareNotQueuedError with the thread."""
    conversation = slack_post_new_thread(slack, share.channel, share_post_text(link))
    item = InboxItem(
        id=f"{SHARE_ITEM_ID_PREFIX}{id_gen.new_id()}",
        author=share.author,
        conversation=conversation,
        is_thread_reply=False,
        raw_text=share_request_text(link),
        received_at=clock.now(),
        mentioned=True,
    )
    try:
        inbox_store.append(item)
    except (InboxError, OSError) as e:
        logger.warning(
            f"share posted but not queued id={item.id} conversation={conversation.key}: "
            f"{type(e).__name__}"
        )
        _say_not_queued(slack, conversation)
        raise ShareNotQueuedError(conversation) from e
    logger.info(
        f"share queued id={item.id} conversation={conversation.key} "
        f"url_len={len(link.url)} note_len={len(link.note)}"
    )
    return conversation


def _say_not_queued(slack: SlackAdapter, conversation: Conversation) -> None:
    # Best effort: when this reply fails too, the error and its exit code still say it.
    try:
        slack_post(slack, conversation, SHARE_NOT_QUEUED_REPLY)
    except SlackPostError as e:
        logger.warning(
            f"could not say the share was not queued conversation={conversation.key}: "
            f"{type(e).__name__}"
        )


def share_post_text(link: SharedLink) -> str:
    # The note is quoted under the link. Its `&`, `<` and `>` are escaped here because
    # to_slack_mrkdwn keeps a Slack entity typed as is: without this, `<!channel>` in the note
    # would notify the channel. to_slack_mrkdwn decodes entities before escaping again, so
    # the note is shown as typed, except that an entity typed in it (`&lt;`) shows decoded
    # (`<`). Markdown links in the note stay text unless they point to a web or mail address.
    text = f"{SHARED_FROM_PHONE}: <{link.url}>"
    if not link.note:
        return text
    quoted = "\n".join(f"> {_escape_slack(line)}" for line in link.note.split("\n"))
    return f"{text}\n{quoted}"


def share_request_text(link: SharedLink) -> str:
    # What the person asked, as the orchestrator reads it: the note, then the link on its own
    # line.
    return f"{link.note}\n{link.url}" if link.note else link.url


def _escape_slack(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def share_reply_line(slack: SlackAdapter, conversation: Conversation) -> str:
    # The line `pan share` prints for the phone: the thread's link, or its channel and ts when
    # Slack gives no link (the share itself worked).
    channel = conversation.slack_channel()
    link = slack.permalink(channel, conversation.id)
    return link if link is not None else f"{channel} {conversation.id}"
