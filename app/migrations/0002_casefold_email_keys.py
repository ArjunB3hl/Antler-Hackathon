"""Recompute users.email_normalized with app.identity.email_key (Unicode case fold).

0001-era rows hold keys made with str.lower(), which is not a case fold: "ς" and
"Σ" lowered differently, so one address could register twice. If any existing
accounts now share a key, this migration refuses to run (fails closed) and names
only the user ids; an operator must resolve them (see README). Merging or
renaming accounts automatically would be worse than not starting.
"""

from __future__ import annotations

import psycopg

from app.db import MigrationRefused
from app.identity import email_key, find_key_collisions


def migrate(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        # Readers may continue; registrations wait until this transaction ends.
        cur.execute("LOCK TABLE users IN EXCLUSIVE MODE")
        cur.execute("SELECT id, email, email_normalized FROM users ORDER BY created_at, id")
        rows = cur.fetchall()

        collisions = find_key_collisions((user_id, email) for user_id, email, _ in rows)
        if collisions:
            ids = [user_id for group in collisions for user_id in group]
            raise MigrationRefused(
                f"{len(collisions)} group(s) of accounts share a case-folded email key; "
                f"user ids: {', '.join(ids)}"
            )

        changed = [
            (user_id, email_key(email))
            for user_id, email, old_key in rows
            if email_key(email) != old_key
        ]
        # Two phases, so a new key can never meet another row's not-yet-updated old key
        # in the unique index. Placeholders contain no "@", so they cannot equal any
        # email key, and each embeds its row's unique id.
        for user_id, _ in changed:
            cur.execute(
                "UPDATE users SET email_normalized = %s WHERE id = %s",
                (f"migrating:{user_id}", user_id),
            )
        for user_id, new_key in changed:
            cur.execute(
                "UPDATE users SET email_normalized = %s WHERE id = %s", (new_key, user_id)
            )
