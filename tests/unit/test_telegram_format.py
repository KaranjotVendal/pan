from __future__ import annotations

import html
import re
from html.parser import HTMLParser

import pytest

from pan.frontend.telegram.format import (
    FormattedPart,
    formatted_message_parts,
    formatted_parts,
    markdown_to_telegram_html,
)
from pan.utils.config import TELEGRAM_MESSAGE_MAX_LENGTH

# The Markdown sessions write, as the Telegram HTML pan sends (parse mode HTML), and that HTML
# cut into parts that are each valid on their own.


@pytest.mark.parametrize(
    "markdown, expected_html",
    [
        ("**bold** and __also bold__", "<b>bold</b> and <b>also bold</b>"),
        ("*italic* and _also italic_", "<i>italic</i> and <i>also italic</i>"),
        ("***both***", "<b><i>both</i></b>"),
        ("~~gone~~", "<s>gone</s>"),
        ("snake_case_name and my_file_name.py", "snake_case_name and my_file_name.py"),
        ("edit __init__.py and _config_.yaml", "edit __init__.py and _config_.yaml"),
        ("2 * 3 * 4 and a*b", "2 * 3 * 4 and a*b"),
        ("run `a*b_c*d` now", "run <code>a*b_c*d</code> now"),
        ("`x < y && z`", "<code>x &lt; y &amp;&amp; z</code>"),
        ("`**not bold**`", "<code>**not bold**</code>"),
        (
            "```python\nprint(1 < 2)\n```",
            '<pre><code class="language-python">print(1 &lt; 2)</code></pre>',
        ),
        ("```\n**not bold** _x_\n```", "<pre>**not bold** _x_</pre>"),
        ('```py title="x"\npass\n```', '<pre><code class="language-py">pass</code></pre>'),
        ("```c++\nint x;\n```", '<pre><code class="language-c++">int x;</code></pre>'),
        ("```\nnever closed\n**x**", "<pre>never closed\n**x**</pre>"),
        (
            "see [the docs](https://example.com/a?b=1&c=2)",
            'see <a href="https://example.com/a?b=1&amp;c=2">the docs</a>',
        ),
        (
            "[mail me](mailto:someone@example.com)",
            '<a href="mailto:someone@example.com">mail me</a>',
        ),
        ('[q](https://example.com/"x")', '<a href="https://example.com/&quot;x&quot;">q</a>'),
        ("[x](javascript:alert(1))", "[x](javascript:alert(1))"),
        ("[notes](notes_file_name.md)", "[notes](notes_file_name.md)"),
        ("[`pan up`](https://example.com)", '<a href="https://example.com">pan up</a>'),
        ("https://example.com/_a_/b_c", "https://example.com/_a_/b_c"),
        ("# Title", "<b>Title</b>"),
        ("## Next steps ##", "<b>Next steps</b>"),
        ("### Run `pan up`", "<b>Run </b><code>pan up</code>"),
        ("- one\n* two\n+ three\n  - nested", "• one\n• two\n• three\n  • nested"),
        ("- **bold** item", "• <b>bold</b> item"),
        ("1. first\n2. second", "1. first\n2. second"),
        ("> said this\n> and <that>", "<blockquote>said this\nand &lt;that&gt;</blockquote>"),
        ("> **quoted** bold", "<blockquote><b>quoted</b> bold</blockquote>"),
        ("before\n> quoted\nafter", "before\n<blockquote>quoted</blockquote>\nafter"),
        (
            "| a | b |\n|---|---|\n| 1 | **2** |",
            "<pre>| a | b |\n|---|---|\n| 1 | **2** |</pre>",
        ),
        ("a & b < c > d", "a &amp; b &lt; c &gt; d"),
        ("&amp; stays as typed", "&amp;amp; stays as typed"),
        ("**use `pan up` now**", "<b>use </b><code>pan up</code><b> now</b>"),
        ("*a **b** c*", "<i>a <b>b</b> c</i>"),
        ("**not closed and `tick", "**not closed and `tick"),
        ("_open only and ~~never", "_open only and ~~never"),
        ("para one\n\npara two", "para one\n\npara two"),
    ],
    ids=[
        "bold",
        "italic",
        "bold-italic",
        "strikethrough",
        "snake-case",
        "dunder-and-file-names",
        "spaced-and-inner-stars",
        "code-with-markers",
        "code-escaped",
        "code-not-formatted",
        "fence-language",
        "fence-no-language",
        "fence-info-string",
        "fence-language-symbols",
        "fence-unclosed",
        "link",
        "link-mailto",
        "link-quote-escaped",
        "link-bad-scheme",
        "link-relative",
        "link-code-label",
        "bare-url",
        "heading",
        "heading-closing-hashes",
        "heading-with-code",
        "bullets",
        "bullet-with-bold",
        "numbered",
        "quote",
        "quote-formatted",
        "quote-between-text",
        "table",
        "escaping",
        "escaped-entity",
        "bold-around-code",
        "bold-in-italic",
        "unclosed-bold-and-tick",
        "unclosed-underscore-and-tilde",
        "blank-line",
    ],
)
def test_markdown_becomes_telegram_html(markdown: str, expected_html: str) -> None:
    assert markdown_to_telegram_html(markdown) == expected_html


def test_a_long_quote_is_expandable() -> None:
    quote = "\n".join(f"> line {number}" for number in range(13))

    converted = markdown_to_telegram_html(quote)

    assert converted.startswith("<blockquote expandable>line 0\n")
    assert converted.endswith("line 12</blockquote>")


def test_a_short_quote_is_not_expandable() -> None:
    quote = "\n".join(f"> line {number}" for number in range(12))

    assert markdown_to_telegram_html(quote).startswith("<blockquote>line 0\n")


_ALLOWED_TAGS = {"b", "i", "s", "u", "code", "pre", "a", "blockquote"}


class _BalanceChecker(HTMLParser):
    # Records whether every tag is one Telegram supports and closed in order.
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.open_tags: list[str] = []
        self.problems: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _ALLOWED_TAGS:
            self.problems.append(f"unsupported <{tag}>")
        self.open_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.open_tags or self.open_tags.pop() != tag:
            self.problems.append(f"unbalanced </{tag}>")


def _is_valid_html(part: str) -> bool:
    checker = _BalanceChecker()
    checker.feed(part)
    checker.close()
    return not checker.problems and not checker.open_tags


def _visible(part: str) -> str:
    return html.unescape(re.sub(r"<[^>]*>", "", part))


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def test_a_short_answer_is_one_part_with_its_source_as_plain() -> None:
    parts = formatted_parts("**done**: see `x`")

    assert parts == [
        FormattedPart(html="<b>done</b>: see <code>x</code>", plain="**done**: see `x`")
    ]


def test_a_code_block_cut_is_closed_and_reopened_with_its_language() -> None:
    code_lines = [f"value_{number} = compute({number})" for number in range(200)]
    markdown = "Here:\n```python\n" + "\n".join(code_lines) + "\n```\nDone."

    parts = formatted_parts(markdown, max_length=1000)

    assert len(parts) > 2
    for part in parts:
        assert _is_valid_html(part.html)
        assert _utf16_length(_visible(part.html)) <= 1000
    for part in parts[1:-1]:
        assert part.html.startswith('<pre><code class="language-python">')
        assert part.html.endswith("</code></pre>")
    visible_lines = "\n".join(_visible(part.html) for part in parts).split("\n")
    assert visible_lines == ["Here:", *code_lines, "Done."]


def test_a_quote_cut_is_closed_and_reopened() -> None:
    markdown = "\n".join(f"> quoted line {number} " + "q" * 40 for number in range(60))

    parts = formatted_parts(markdown, max_length=800)

    assert len(parts) > 1
    for part in parts:
        assert _is_valid_html(part.html)
        assert part.html.startswith("<blockquote expandable>")
        assert part.html.endswith("</blockquote>")


def test_no_part_cuts_inside_a_tag_and_each_fits_by_utf16_count() -> None:
    line = "**\N{ROCKET} bold** and [a link](https://example.com/x) and `co<de>` \N{GRINNING FACE}"
    markdown = "\n".join(f"- {line} {number}" for number in range(300))

    parts = formatted_parts(markdown, max_length=500)

    assert len(parts) > 1
    for part in parts:
        assert _is_valid_html(part.html)
        assert _utf16_length(_visible(part.html)) <= 500


def test_a_cut_prefers_a_blank_line() -> None:
    first = "a" * 30
    second = "b" * 30
    markdown = f"{first}\n{first}\n\n{second}\n{second}"

    parts = formatted_parts(markdown, max_length=100)

    assert [part.html for part in parts] == [f"{first}\n{first}", f"{second}\n{second}"]


def test_a_line_longer_than_a_part_is_cut_without_breaking_an_escape() -> None:
    markdown = "&" * 250

    parts = formatted_parts(markdown, max_length=100)

    assert len(parts) == 3
    for part in parts:
        assert _is_valid_html(part.html)
        assert _utf16_length(_visible(part.html)) <= 100
    assert "".join(_visible(part.html) for part in parts) == markdown


def test_an_emoji_is_never_cut_in_half() -> None:
    markdown = "\N{GRINNING FACE}" * 75

    parts = formatted_parts(markdown, max_length=100)

    assert [_utf16_length(_visible(part.html)) for part in parts] == [100, 50]
    assert "".join(_visible(part.html) for part in parts) == markdown


def test_each_parts_plain_text_is_its_own_source() -> None:
    markdown = "**intro**\n\n```sh\n" + "\n".join(f"echo {n}" for n in range(100)) + "\n```"

    parts = formatted_parts(markdown, max_length=300)

    assert parts[0].plain.startswith("**intro**")
    assert "\n".join(part.plain for part in parts).replace("\n", "") == markdown.replace("\n", "")


def test_message_parts_are_labelled_when_there_is_more_than_one() -> None:
    markdown = "\n\n".join(f"**part** {number} " + "x" * 3000 for number in range(3))

    parts = formatted_message_parts(markdown)

    assert len(parts) == 3
    assert [part.html.split("\n", 1)[0] for part in parts] == ["(1/3)", "(2/3)", "(3/3)"]
    assert [part.plain.split("\n", 1)[0] for part in parts] == ["(1/3)", "(2/3)", "(3/3)"]
    assert all(_utf16_length(_visible(part.html)) <= TELEGRAM_MESSAGE_MAX_LENGTH for part in parts)


def test_one_message_part_is_not_labelled() -> None:
    assert formatted_message_parts("_hi_") == [FormattedPart(html="<i>hi</i>", plain="_hi_")]


def test_an_empty_answer_has_no_parts() -> None:
    assert formatted_message_parts("\n\n") == []
