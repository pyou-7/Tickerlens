"""Earnings exhibits shipped with the suite.

Each file under ``fixtures/exhibits`` is a public SEC EX-99 filing reduced to
the block text ``_html_to_text`` already produces. The original markup is
mostly inline styling (about 0.5–1.5MB). Re-wrapping that text in paragraphs
matches the filing byte-for-byte at the extractor boundary, so a pin against
the shipped file is the same pin as one against the developer cache. The
source URL is in an HTML comment at the top of each file.

Tests that still need other exhibits keep reading the developer cache and
stay skipped when that directory is absent.
"""

from __future__ import annotations

from pathlib import Path

EXHIBIT_DIR = Path(__file__).resolve().parent / "fixtures" / "exhibits"


def shipped_exhibit(name: str) -> str:
    """Return the shipped exhibit HTML named ``name`` (for example ``AJG_2025-12-31.html``)."""
    path = EXHIBIT_DIR / name
    if not path.is_file():
        raise FileNotFoundError(path)
    return path.read_text(encoding="utf-8")
