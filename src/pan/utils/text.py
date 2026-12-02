from __future__ import annotations

import re

from pan.utils.config import STATUS_LABEL_MAX_LENGTH

_ELLIPSIS = "..."
# A word holding a web address, from its first character (so a `<` or `(` before the scheme goes
# with it) to the next whitespace.
_URL_WORD = re.compile(r"\S*https?://\S*", re.IGNORECASE)


def status_label(task: str, max_length: int = STATUS_LABEL_MAX_LENGTH) -> str:
    # The task on one line: whitespace collapsed, cut short with "..." past max_length. A cut
    # never lands inside a web address: a cut-off address would show as a working link to the
    # wrong place, so the label ends before it instead ("..." alone when the task starts with
    # one).
    short_task = " ".join(task.split())
    if len(short_task) <= max_length:
        return short_task
    cut = max_length - len(_ELLIPSIS)
    for url_word in _URL_WORD.finditer(short_task):
        if url_word.start() < cut < url_word.end():
            cut = url_word.start()
            break
    return short_task[:cut].rstrip() + _ELLIPSIS
