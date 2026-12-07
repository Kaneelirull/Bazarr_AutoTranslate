"""Recognize complete English-to-Swedish song credits in copied-text review."""
from __future__ import annotations

import re

_COPY_RULES = {"copied_source", "ambiguous_copied_source"}


def _credit(text: str, attribution: str) -> tuple[str, str] | None:
    # A full match keeps lyrics, unquoted credits, and extra cue text out of the rule.
    # Do not let a title or artist absorb another quoted credit or music marker.
    match = re.fullmatch(
        rf'♪\s*(?:"([^"“”♪]+)"|“([^"“”♪]+)”)\s+{attribution}\s+([^"“”♪]+?)\s*♪',
        " ".join(text.split()),
    )
    if not match:
        return None
    title = (match[1] or match[2]).strip()
    artist = match[3].strip()
    return (title, artist) if title and artist else None


def verifies_music_credit(cue: dict, source_language: str, target_language: str) -> bool:
    if (source_language, target_language) != ("en", "sv"):
        return False
    rules = set(cue["rules"])
    if not rules or not rules <= _COPY_RULES:
        return False
    source = _credit(cue["sourceText"], "by")
    return source is not None and source == _credit(cue["targetText"], "av")
