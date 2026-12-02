"""The IND public register of recognised sponsors, "regular labour and highly skilled migrants" (the work section).

The page is an HTML table of organisation names and KvK (Chamber of Commerce) numbers. It is public, fetched without
any login, through the instrumented external client. A saved copy of the page (or a CSV of name,number) can be read
instead when the site cannot be reached from this machine.
"""
from __future__ import annotations

import csv
import io
import re

from app.services.external_api import external_client
from app.services.outreach.registers.base import RegisterEntry, RegisterUnavailable, table_rows
from app.services.outreach.text import plain
from app.services.url_safety import check_public_url

URL = "https://ind.nl/en/public-register-recognised-sponsors/public-register-regular-labour-and-highly-skilled-migrants"
MAX_BYTES = 20_000_000


class IndNetherlands:
    url = URL

    def fetch(self) -> str:
        check_public_url(self.url)
        try:
            with external_client("WEB", service="ind_register", operation="register_fetch", timeout=60,
                                 follow_redirects=True) as client:
                response = client.get(self.url, headers={"Accept": "text/html"})
                response.raise_for_status()
                if len(response.content) > MAX_BYTES:
                    raise RegisterUnavailable("The IND register page was larger than expected")
                return response.text
        except RegisterUnavailable:
            raise
        except Exception as exc:  # network, HTTP or decoding: the local copy stays as it was
            raise RegisterUnavailable(f"The IND register could not be fetched ({type(exc).__name__})") from exc

    def parse(self, document: str) -> list[RegisterEntry]:
        rows = table_rows(document) if "<t" in document.lower() else list(csv.reader(io.StringIO(document)))
        entries: dict[str, RegisterEntry] = {}
        for row in rows:
            cells = [plain(cell, 300) for cell in row if cell is not None]
            if not cells or not cells[0]:
                continue
            name = cells[0]
            if name.lower() in {"organisation", "organization", "organisatie", "name", "naam"}:
                continue  # header row
            number = next((re.sub(r"\D", "", cell) for cell in cells[1:] if re.fullmatch(r"\s*\d{6,12}\s*", cell)),
                          None)
            entries.setdefault(name.lower(), RegisterEntry(registered_name=name, registration_number=number))
        if not entries:
            raise RegisterUnavailable("No organisations were found in the IND register page")
        return list(entries.values())
