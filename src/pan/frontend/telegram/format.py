from __future__ import annotations

import html
import re
from collections.abc import Sequence

from pydantic import BaseModel

from pan.frontend.slack_format import table_end
from pan.frontend.telegram.render import cut_line, telegram_length
from pan.utils.config import (
    TELEGRAM_HTML_PLACEHOLDER_TEMPLATE,
    TELEGRAM_MESSAGE_PART_MAX_LENGTH,
    TELEGRAM_QUOTE_EXPANDABLE_AFTER_LINES,
)

# A session's answer, written in GitHub-flavoured Markdown, as Telegram HTML (parse mode HTML),
# cut into parts that are each valid HTML on their own. Only the tags Telegram supports are made:
# b, i, s, code, pre (with code and a language class), a (http, https and mailto only) and
# blockquote (expandable when long). Everything else is escaped and shown as typed. Inline
# formatting never spans lines, so every line is balanced by itself and a part can be cut at any
# line end; a code block or quote cut between parts is closed at the cut and opened again in the
# next part. Everything here is pure.

# Block level.
_FENCE_OPEN = re.compile(r"^\s*```\s*([^\s`]*)[^`]*$")
_FENCE_CLOSE = re.compile(r"^\s*```+\s*$")
_LANGUAGE_UNSAFE = re.compile(r"[^\w+#.-]")
_QUOTE_LINE = re.compile(r"^\s{0,3}>")
_QUOTE_MARKERS = re.compile(r"^\s*(?:>\s?)+")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_BULLET_MARK = "\N{BULLET} "

# Inline, on one line. Code first, so nothing inside it is formatted; links and bare addresses
# next, so their underscores are never read as emphasis; emphasis last, on the escaped text.
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_MARKDOWN_LINK = re.compile(r"(?<!!)\[([^\]\n]+)\]\(([^()\s]*(?:\([^()\s]*\)[^()\s]*)*)\)")
_LINKABLE_TARGET = re.compile(r"^(?:https?://|mailto:)\S", re.IGNORECASE)
_BARE_ADDRESS = re.compile(r"(?:https?://|mailto:)[^\s<>]+", re.IGNORECASE)
_BOLD_ITALIC = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
# Underscores only outside a word, and not before a file extension, so snake_case_name,
# __init__.py and _config_.yaml stay as typed.
_UNDERSCORE_BOLD = re.compile(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w|\.\w)")
_ITALIC = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_UNDERSCORE_ITALIC = re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w|\.\w)")
_STRIKETHROUGH = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
# Telegram lets bold, italic and the rest contain anything but code, and a link contain nothing
# but those: emphasis is closed around a code span, and a link's label loses its code marks.
_CODE_ELEMENT = re.compile(r"(<code>.*?</code>)")
_TAG = re.compile(r"<[^>]*>")


class FormattedPart(BaseModel, frozen=True):
    # One message of a formatted answer: its Telegram HTML, and the Markdown it came from, sent
    # instead when Telegram refuses the HTML.
    html: str
    plain: str


class _Container(BaseModel, frozen=True):
    # A pre block or a quote the line sits in; `index` tells two neighbouring ones apart.
    index: int
    open_tag: str
    close_tag: str


class _Line(BaseModel, frozen=True):
    # One line of the answer: its HTML (balanced by itself), the Markdown it came from and the
    # block it sits in (None at the top level). A code line's HTML is its escaped text.
    html: str
    source: str
    container: _Container | None = None

    @property
    def visible(self) -> str:
        return html.unescape(_TAG.sub("", self.html))

    @property
    def visible_length(self) -> int:
        return telegram_length(self.visible)

    @property
    def is_blank(self) -> bool:
        return self.container is None and not self.html


def _escape(text: str) -> str:
    return html.escape(text, quote=False)


def _wrap_outside_code(tag: str, inner_html: str) -> str:
    # `inner_html` inside <tag>, with any code span left outside it.
    pieces = [
        piece if _CODE_ELEMENT.fullmatch(piece) else f"<{tag}>{piece}</{tag}>"
        for piece in _CODE_ELEMENT.split(inner_html)
        if piece
    ]
    return "".join(pieces)


# Each pass's emphasis pattern and the tags it becomes, in order.
_EMPHASIS_PASSES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (_BOLD_ITALIC, ("b", "i")),
    (_BOLD, ("b",)),
    (_UNDERSCORE_BOLD, ("b",)),
    (_ITALIC, ("i",)),
    (_UNDERSCORE_ITALIC, ("i",)),
    (_STRIKETHROUGH, ("s",)),
)


class _InlineConverter:
    # One line's inline Markdown as HTML. Each converted piece is stashed behind a placeholder
    # (already final HTML, holding no placeholder), so a later pass never reads inside it.
    def __init__(self) -> None:
        self._stashed: dict[str, str] = {}
        self._code_texts: dict[str, str] = {}

    def convert(self, text: str) -> str:
        text = text.replace("\x00", "")
        text = _INLINE_CODE.sub(self._convert_code, text)
        text = _MARKDOWN_LINK.sub(self._convert_link, text)
        text = _BARE_ADDRESS.sub(lambda match: self._stash(_escape(match.group(0))), text)
        text = _escape(text)
        for pattern, tags in _EMPHASIS_PASSES:
            text = pattern.sub(lambda match, tags=tags: self._convert_emphasis(match, tags), text)
        return self._restore(text)

    def _stash(self, value: str) -> str:
        key = TELEGRAM_HTML_PLACEHOLDER_TEMPLATE.format(index=len(self._stashed))
        self._stashed[key] = value
        return key

    def _restore(self, value: str) -> str:
        for key, stashed_value in self._stashed.items():
            value = value.replace(key, stashed_value)
        return value

    def _convert_code(self, match: re.Match[str]) -> str:
        code_text = _escape(match.group(1))
        key = self._stash(f"<code>{code_text}</code>")
        self._code_texts[key] = code_text
        return key

    def _code_as_text(self, value: str, *, backticks: str) -> str:
        # The code spans in `value` as their text (in `backticks`), so a link holds no code.
        for key, code_text in self._code_texts.items():
            value = value.replace(key, f"{backticks}{html.unescape(code_text)}{backticks}")
        return value

    def _convert_link(self, match: re.Match[str]) -> str:
        label, target = match.group(1), match.group(2)
        if not _LINKABLE_TARGET.match(target):
            return self._stash(_escape(self._code_as_text(match.group(0), backticks="`")))
        label_html = _escape(self._code_as_text(label, backticks=""))
        return self._stash(f'<a href="{html.escape(target, quote=True)}">{label_html}</a>')

    def _convert_emphasis(self, match: re.Match[str], tags: tuple[str, ...]) -> str:
        inner = self._restore(match.group(1))
        for tag in reversed(tags):
            inner = _wrap_outside_code(tag, inner)
        return self._stash(inner)


def _inline_html(text: str) -> str:
    return _InlineConverter().convert(text)


def _text_line_html(line: str) -> str:
    # A heading as a bold line, a bullet as "• ", anything else (a numbered item too) as typed.
    heading = _HEADING.match(line)
    if heading is not None:
        return _wrap_outside_code("b", _inline_html(heading.group(1)))
    bullet = _BULLET.match(line)
    if bullet is not None:
        return f"{bullet.group(1)}{_BULLET_MARK}{_inline_html(bullet.group(2))}"
    return _inline_html(line)


def _code_container(index: int, language: str | None) -> _Container:
    if language:
        return _Container(
            index=index,
            open_tag=f'<pre><code class="language-{html.escape(language, quote=True)}">',
            close_tag="</code></pre>",
        )
    return _Container(index=index, open_tag="<pre>", close_tag="</pre>")


def _quote_container(index: int, line_count: int) -> _Container:
    expandable = line_count > TELEGRAM_QUOTE_EXPANDABLE_AFTER_LINES
    return _Container(
        index=index,
        open_tag="<blockquote expandable>" if expandable else "<blockquote>",
        close_tag="</blockquote>",
    )


def _fenced_lines(
    source_lines: list[str], index: int, container_index: int
) -> tuple[list[_Line], int]:
    # The fenced block opening at source_lines[index], to its closing fence or the end of the
    # answer, and the index after it. The fences' own source goes with the first and last line.
    opening = source_lines[index]
    fence = _FENCE_OPEN.match(opening)
    language = _LANGUAGE_UNSAFE.sub("", fence.group(1)) if fence is not None else ""
    end = index + 1
    while end < len(source_lines) and not _FENCE_CLOSE.match(source_lines[end]):
        end += 1
    closing = source_lines[end] if end < len(source_lines) else None
    code_lines = source_lines[index + 1 : end]
    if not code_lines:
        block_source = "\n".join(line for line in (opening, closing) if line is not None)
        return [_Line(html="", source=block_source)], end + 1
    container = _code_container(container_index, language or None)
    sources = list(code_lines)
    sources[0] = f"{opening}\n{sources[0]}"
    if closing is not None:
        sources[-1] = f"{sources[-1]}\n{closing}"
    lines = [
        _Line(html=_escape(code_line), source=source, container=container)
        for code_line, source in zip(code_lines, sources, strict=True)
    ]
    return lines, end + 1


def _answer_lines(markdown: str) -> list[_Line]:
    source_lines = markdown.replace("\r\n", "\n").split("\n")
    lines: list[_Line] = []
    container_count = 0
    index = 0
    while index < len(source_lines):
        source_line = source_lines[index]
        if _FENCE_OPEN.match(source_line):
            fenced, index = _fenced_lines(source_lines, index, container_count)
            container_count += 1
            lines.extend(fenced)
            continue
        body_end = table_end(source_lines, index)
        if body_end is not None:
            container = _Container(index=container_count, open_tag="<pre>", close_tag="</pre>")
            container_count += 1
            lines.extend(
                _Line(html=_escape(row), source=row, container=container)
                for row in source_lines[index:body_end]
            )
            index = body_end
            continue
        if _QUOTE_LINE.match(source_line):
            quote_end = index
            while quote_end < len(source_lines) and _QUOTE_LINE.match(source_lines[quote_end]):
                quote_end += 1
            quoted = source_lines[index:quote_end]
            container = _quote_container(container_count, len(quoted))
            container_count += 1
            lines.extend(
                _Line(
                    html=_text_line_html(_QUOTE_MARKERS.sub("", row)),
                    source=row,
                    container=container,
                )
                for row in quoted
            )
            index = quote_end
            continue
        lines.append(_Line(html=_text_line_html(source_line), source=source_line))
        index += 1
    return lines


def _render(lines: Sequence[_Line]) -> str:
    # The lines as one message: each run of lines in one block inside its tags.
    chunks: list[str] = []
    group: list[str] = []
    group_container: _Container | None = None

    def close_group() -> None:
        nonlocal group, group_container
        if group_container is not None:
            body = "\n".join(group)
            chunks.append(f"{group_container.open_tag}{body}{group_container.close_tag}")
        group, group_container = [], None

    for line in lines:
        if line.container is None:
            close_group()
            chunks.append(line.html)
        elif line.container == group_container:
            group.append(line.html)
        else:
            close_group()
            group_container = line.container
            group = [line.html]
    close_group()
    return "\n".join(chunks)


def markdown_to_telegram_html(markdown: str) -> str:
    return _render(_answer_lines(markdown))


def _fitting_lines(line: _Line, max_length: int) -> list[_Line]:
    # A line longer than a part, cut into pieces of its visible text that each fit (never inside
    # a character or an escape), escaped and in the same block: its inline formatting is lost.
    if line.visible_length <= max_length:
        return [line]
    return [
        _Line(html=_escape(piece), source=piece, container=line.container)
        for piece in cut_line(line.visible, max_length)
    ]


def _blank_cut(lines: list[_Line], max_length: int) -> int | None:
    # The last top-level blank line to cut at, if the part before it holds at least half a part.
    length = 0
    best: int | None = None
    for index, line in enumerate(lines):
        if index > 0 and line.is_blank and length >= max_length // 2:
            best = index
        length += line.visible_length + (1 if index > 0 else 0)
    return best


def _trimmed(lines: list[_Line]) -> list[_Line]:
    start, end = 0, len(lines)
    while start < end and lines[start].is_blank:
        start += 1
    while end > start and lines[end - 1].is_blank:
        end -= 1
    return lines[start:end]


def _split_lines(lines: list[_Line], max_length: int) -> list[list[_Line]]:
    # Lines into parts whose visible text is at most max_length (Telegram's count): a part ends
    # at the last blank line when one leaves it at least half full, else at the last line that
    # fits.
    parts: list[list[_Line]] = []
    current: list[_Line] = []
    current_length = 0
    for fitting_line in (piece for line in lines for piece in _fitting_lines(line, max_length)):
        added_length = fitting_line.visible_length + (1 if current else 0)
        if current and current_length + added_length > max_length:
            cut = _blank_cut(current, max_length)
            if cut is None:
                parts.append(current)
                current = []
            else:
                parts.append(current[:cut])
                current = current[cut + 1 :]
            current_length = sum(line.visible_length for line in current) + max(len(current) - 1, 0)
            if current and current_length + 1 + fitting_line.visible_length > max_length:
                parts.append(current)
                current, current_length = [], 0
            added_length = fitting_line.visible_length + (1 if current else 0)
        current.append(fitting_line)
        current_length += added_length
    parts.append(current)
    return [trimmed for part in parts if (trimmed := _trimmed(part))]


def formatted_parts(
    markdown: str, max_length: int = TELEGRAM_MESSAGE_PART_MAX_LENGTH
) -> list[FormattedPart]:
    return [
        FormattedPart(html=_render(part), plain="\n".join(line.source for line in part))
        for part in _split_lines(_answer_lines(markdown), max_length)
    ]


def formatted_message_parts(markdown: str) -> list[FormattedPart]:
    # An answer as its messages, each labelled "(k/n)" when there is more than one; none for an
    # answer with nothing to show.
    parts = formatted_parts(markdown)
    if len(parts) <= 1:
        return parts
    return [
        FormattedPart(
            html=f"({index}/{len(parts)})\n{part.html}",
            plain=f"({index}/{len(parts)})\n{part.plain}",
        )
        for index, part in enumerate(parts, start=1)
    ]
