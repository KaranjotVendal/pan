from __future__ import annotations

from pan.core.errors import SlackMarkdownRejectedError
from pan.core.models import Conversation
from pan.core.seams import SlackAdapter
from pan.frontend.slack_format import split_for_slack, to_slack_mrkdwn
from pan.utils.config import SLACK_MARKDOWN_FALLBACK_MAX_LENGTH, SLACK_MARKDOWN_PART_MAX_LENGTH
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def slack_post(adapter: SlackAdapter, conversation: Conversation, text: str) -> None:
    # The one function every worker->thread post routes through (INV-4). The message
    # body is never logged — only its length — so no payload leaks (INV-9). A conversation
    # with no channel raises SlackPostError.
    channel = conversation.slack_channel()
    logger.info(f"slack-post thread={conversation.id} len={len(text)}")
    # Normalize GFM to Slack mrkdwn at the single egress, so every source (orchestrator
    # summaries, worker hook output, acks, relay/read replies) renders correctly (INV-4).
    adapter.post_message(channel, conversation.id, to_slack_mrkdwn(text))


def slack_post_parts(
    adapter: SlackAdapter, conversation: Conversation, text: str, *, part_label: str | None = None
) -> None:
    # A long message as several posts in order, each labelled "(k/n)" when there is more
    # than one. With part_label (the text is part "k/n" of a longer answer) every post carries
    # it too: "(k/n)" alone, or "(k/n, i/m)" when the part itself takes several posts. Every
    # part still goes through slack_post (INV-4).
    pieces = split_for_slack(text)
    for index, piece in enumerate(pieces, start=1):
        labels = [part_label] if part_label else []
        if len(pieces) > 1:
            labels.append(f"{index}/{len(pieces)}")
        slack_post(adapter, conversation, f"({', '.join(labels)})\n{piece}" if labels else piece)


def markdown_fallback(markdown: str) -> str:
    # The notification text of a markdown post: its first non-blank line, cut to
    # SLACK_MARKDOWN_FALLBACK_MAX_LENGTH characters.
    first_line = next((line.strip() for line in markdown.splitlines() if line.strip()), "")
    return first_line[:SLACK_MARKDOWN_FALLBACK_MAX_LENGTH]


def slack_post_markdown(adapter: SlackAdapter, conversation: Conversation, markdown: str) -> None:
    # A session's answer as Slack markdown blocks, one per message: split at
    # SLACK_MARKDOWN_PART_MAX_LENGTH (a code fence open at a cut is closed and reopened) and
    # labelled "(k/n)" when there is more than one part. A part Slack refuses as a markdown
    # block is posted again through slack_post_parts (Slack mrkdwn, keeping its label), so no
    # answer is lost. Only
    # lengths and part numbers are logged (INV-9).
    channel = conversation.slack_channel()
    parts = split_for_slack(markdown, SLACK_MARKDOWN_PART_MAX_LENGTH)
    for index, part in enumerate(parts, start=1):
        part_label = f"{index}/{len(parts)}" if len(parts) > 1 else None
        labelled = f"({part_label})\n{part}" if part_label else part
        logger.info(
            f"slack-post markdown thread={conversation.id} part={index}/{len(parts)} "
            f"len={len(labelled)}"
        )
        try:
            adapter.post_markdown(channel, conversation.id, labelled, markdown_fallback(labelled))
        except SlackMarkdownRejectedError as e:
            logger.warning(
                f"markdown block refused, posting as mrkdwn thread={conversation.id} "
                f"part={index}/{len(parts)}: {e}"
            )
            slack_post_parts(adapter, conversation, part, part_label=part_label)
