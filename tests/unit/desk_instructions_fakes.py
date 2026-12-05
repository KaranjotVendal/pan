from __future__ import annotations

from pathlib import Path


class FakeDeskInstructions:
    # Records each folder pan asked to hold the desk's instructions; `written` is what
    # install answers (False: a file pan did not write was kept, or the write failed).
    def __init__(self, *, written: bool = True) -> None:
        self.installed_into: list[Path] = []
        self.written = written

    def install(self, folder: Path) -> bool:
        self.installed_into.append(folder)
        return self.written
