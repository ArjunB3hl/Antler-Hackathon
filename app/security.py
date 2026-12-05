"""Password hashing and session-token generation.

Passwords: argon2id. Hashing is CPU- and memory-heavy, so it runs in a worker
thread behind a small per-process limiter; the event loop never blocks and at
most two hashes (about 19 MiB each) run at once per uvicorn worker.

Tokens: opaque 256-bit random strings. Only their SHA-256 digest is stored, so
the sessions table cannot be replayed if it leaks. There is no signing secret.
"""

from __future__ import annotations

import hashlib
import secrets

import anyio
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

HASH_CONCURRENCY = 2

_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)


def create_hash_limiter() -> anyio.CapacityLimiter:
    """One limiter per worker process, created in the app lifespan."""
    return anyio.CapacityLimiter(HASH_CONCURRENCY)


async def hash_password(password: str, limiter: anyio.CapacityLimiter) -> str:
    return await anyio.to_thread.run_sync(_hasher.hash, password, limiter=limiter)


async def verify_password(
    password_hash: str, password: str, limiter: anyio.CapacityLimiter
) -> bool:
    """One argon2 verification in a worker thread: True on a match, False on a mismatch.

    Only VerifyMismatchError means "wrong password". Any other failure (an invalid stored
    hash, a backend error) propagates to the sanitized 500 path, so it is never recorded
    as a failed login and never creates a session (Astra LOGIN-VERIFY).
    """

    def check() -> bool:
        try:
            return _hasher.verify(password_hash, password)
        except VerifyMismatchError:
            return False

    return await anyio.to_thread.run_sync(check, limiter=limiter)


async def create_dummy_hash(limiter: anyio.CapacityLimiter) -> str:
    """A hash of a random secret nobody knows, made once per worker at startup.

    Login verifies against it when no account matches, so an unknown email costs
    the same single argon2 verification as a wrong password.
    """
    return await hash_password(secrets.token_urlsafe(32), limiter)


def new_session_token() -> tuple[str, bytes]:
    """Return (token for the client, digest to store)."""
    token = secrets.token_urlsafe(32)
    return token, token_digest(token)


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()
