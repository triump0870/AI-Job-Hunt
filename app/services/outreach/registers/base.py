from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Protocol


@dataclass(frozen=True)
class RegisterEntry:
    registered_name: str
    registration_number: str | None


class RegisterUnavailable(RuntimeError):
    """The register could not be fetched or read; the previous local copy stays as it was."""


class RegisterSource(Protocol):
    url: str

    def fetch(self) -> str: ...

    def parse(self, document: str) -> list[RegisterEntry]: ...


class _Tables(HTMLParser):
    """Collects the text of every table cell, row by row."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def table_rows(document: str) -> list[list[str]]:
    parser = _Tables()
    parser.feed(document)
    parser.close()
    return parser.rows
