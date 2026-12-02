from __future__ import annotations

import pytest

from pan.utils.text import status_label


@pytest.mark.parametrize(
    "task, max_length, expected",
    [
        ("fix the login page", 80, "fix the login page"),
        ("  fix\n the   login\tpage ", 80, "fix the login page"),
        ("fix the login page", 10, "fix the..."),
        ("abcdefghij", 10, "abcdefghij"),
        ("", 80, ""),
    ],
    ids=["short", "whitespace-collapsed", "cut", "exactly-max", "empty"],
)
def test_status_label(task: str, max_length: int, expected: str) -> None:
    assert status_label(task, max_length) == expected


@pytest.mark.parametrize(
    "task, max_length, expected",
    [
        (
            "The person shared this link with no note: <https://x.com/someone/status/1234567890>",
            60,
            "The person shared this link with no note:...",
        ),
        ("see https://x.com/a/b/c/d/e/f now", 24, "see..."),
        ("open https://e.co/a then fix the login page", 30, "open https://e.co/a then fi..."),
        ("fix the login page and the signup page", 20, "fix the login pag..."),
        ("https://x.com/someone/status/1234567890 summarise", 20, "..."),
        ("<https://x.com/someone/status/1234567890>", 20, "..."),
        ("open HTTP://x.com/someone/status/1234567890", 20, "open..."),
    ],
    ids=[
        "cut-inside-bracketed-url",
        "cut-inside-url",
        "cut-after-url",
        "no-url",
        "url-at-start",
        "bracketed-url-at-start",
        "upper-case-scheme",
    ],
)
def test_status_label_never_cuts_inside_a_url(task: str, max_length: int, expected: str) -> None:
    label = status_label(task, max_length)

    assert label == expected
    assert len(label) <= max_length
