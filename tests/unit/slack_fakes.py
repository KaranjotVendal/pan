from __future__ import annotations

from typing import Any

from pan.core.errors import SlackPostError
from pan.core.models import AgentSessionStatus


class StatusPost:
    def __init__(self, channel: str, thread_ts: str, blocks: list[dict[str, Any]], text: str):
        self.channel = channel
        self.thread_ts = thread_ts
        self.blocks = blocks
        self.text = text


class RecordingSlack:
    # Records every kind of Slack write. `posts` holds plain messages as (channel, thread, text);
    # messages posted as blocks (the status message, pan's question with its buttons) are in
    # `status_posts`, edits (a status update, a tapped question) in `status_updates`, and
    # ephemeral messages in `ephemerals` as (channel, thread, user, text). `permalinks` holds
    # the links `permalink` returns, by message ts. Session answers posted as markdown blocks are
    # in `markdown_posts` as (channel, thread, markdown, fallback). Set `update_error`,
    # `post_blocks_error`, `markdown_error` or `ephemeral_error` to make that call fail. Agent
    # session statuses set (agents.sessions.setStatus) are in `session_statuses` as (channel,
    # thread, status); set `session_status_error` to make that call fail.
    def __init__(self) -> None:
        self.posts: list[tuple[str, str, str]] = []
        self.status_posts: list[StatusPost] = []
        self.status_updates: list[tuple[str, str, list[dict[str, Any]], str]] = []
        self.ephemerals: list[tuple[str, str, str, str]] = []
        self.markdown_posts: list[tuple[str, str, str, str]] = []
        self.markdown_error: SlackPostError | None = None
        self.update_error: SlackPostError | None = None
        self.post_blocks_error: SlackPostError | None = None
        self.ephemeral_error: SlackPostError | None = None
        self.session_statuses: list[tuple[str, str, AgentSessionStatus]] = []
        self.session_status_error: SlackPostError | None = None
        # Message links by message ts; a ts not listed has no link.
        self.permalinks: dict[str, str] = {}
        self._next_ts = 0

    def add_reaction(self, channel: str, ts: str, name: str) -> None:  # pragma: no cover
        raise NotImplementedError

    def post_message(self, channel: str, thread_ts: str, text: str) -> None:
        self.posts.append((channel, thread_ts, text))

    def post_blocks(
        self, channel: str, thread_ts: str, blocks: list[dict[str, Any]], text: str
    ) -> str:
        if self.post_blocks_error is not None:
            raise self.post_blocks_error
        self.status_posts.append(StatusPost(channel, thread_ts, blocks, text))
        self._next_ts += 1
        return f"status-{self._next_ts}"

    def post_markdown(self, channel: str, thread_ts: str, markdown: str, fallback: str) -> None:
        if self.markdown_error is not None:
            raise self.markdown_error
        self.markdown_posts.append((channel, thread_ts, markdown, fallback))

    def update_message(
        self, channel: str, ts: str, blocks: list[dict[str, Any]], text: str
    ) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.status_updates.append((channel, ts, blocks, text))

    def post_ephemeral(self, channel: str, thread_ts: str, user: str, text: str) -> None:
        if self.ephemeral_error is not None:
            raise self.ephemeral_error
        self.ephemerals.append((channel, thread_ts, user, text))

    def permalink(self, channel: str, ts: str) -> str | None:
        return self.permalinks.get(ts)

    def set_session_status(self, channel: str, thread_ts: str, status: AgentSessionStatus) -> None:
        if self.session_status_error is not None:
            raise self.session_status_error
        self.session_statuses.append((channel, thread_ts, status))

    def start(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def texts(self) -> list[str]:
        return [text for _channel, _thread, text in self.posts]

    def markdown_texts(self) -> list[str]:
        return [markdown for _channel, _thread, markdown, _fallback in self.markdown_posts]

    def status_texts(self) -> list[str]:
        # The fallback text of every status post and edit, in the order they happened per kind.
        return [post.text for post in self.status_posts] + [
            update[3] for update in self.status_updates
        ]
