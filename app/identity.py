"""Identity rules that must be applied the same way everywhere. Standard library only.

`email_key` is the ONLY way to derive an email's comparison key: the uniqueness
index, login, member invites and holder-email matching must all go through it.
The address as typed is stored and returned separately.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable


def email_key(email: str) -> str:
    """Case-insensitive comparison key: NFC, then Unicode case fold, then NFC again.

    Case folding (not lower()) makes "ς", "σ" and "Σ" equal and folds "ß" to "ss".
    No compatibility folding (NFKC), no trimming, nothing else is changed.
    """
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", email).casefold())


def find_key_collisions(rows: Iterable[tuple[str, str]]) -> list[list[str]]:
    """Given (user id, email) pairs, return groups of ids whose email keys are equal.

    Groups and the ids inside them keep their input order; an empty list means no collision.
    """
    by_key: dict[str, list[str]] = {}
    for user_id, email in rows:
        by_key.setdefault(email_key(email), []).append(user_id)
    return [ids for ids in by_key.values() if len(ids) > 1]
