"""The single admin account, and login sessions."""
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ITERATIONS = 600_000
SESSION_SECONDS = 12 * 3600
MAX_FAILURES, LOCKOUT_SECONDS = 5, 60
MIN_PASSWORD = 10


class Locked(Exception):
    pass


def _hash(password: str, salt: str, iterations: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iterations).hex()


class Auth:
    def __init__(self, path: Path):
        self.path = path
        self.sessions: Dict[str, Tuple[float, str]] = {}  # token -> (expiry, account hash)
        self.failures: Dict[str, List[float]] = {}

    def account(self) -> Optional[dict]:
        # Read every time, so set-password works (and ends old sessions) without a restart.
        try:
            return json.loads(self.path.read_text())
        except FileNotFoundError:
            return None

    def set_password(self, username: str, password: str) -> None:
        if not username.strip():
            raise ValueError("the username can't be empty")
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"the password must be at least {MIN_PASSWORD} characters")
        salt = secrets.token_hex(16)
        write_private(self.path, json.dumps({
            "username": username.strip(), "salt": salt, "iterations": ITERATIONS,
            "hash": _hash(password, salt, ITERATIONS)}))

    def login(self, username: str, password: str, address: str) -> Optional[str]:
        """A session token, or None if the details are wrong. Slow by design: call from a thread."""
        now = time.time()
        recent = [t for t in self.failures.get(address, []) if now - t < LOCKOUT_SECONDS]
        if len(recent) >= MAX_FAILURES:
            raise Locked
        # Counted before checking, so parallel guesses can't slip past the limit.
        self.failures[address] = recent + [now]
        account = self.account()
        if not account:
            return None
        matches = hmac.compare_digest(_hash(password, account["salt"], account["iterations"]), account["hash"])
        if not (hmac.compare_digest(username.strip().encode(), account["username"].encode()) and matches):
            return None
        self.failures.pop(address, None)
        self.sessions = {t: s for t, s in self.sessions.items() if s[0] > now}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (now + SESSION_SECONDS, account["hash"])
        return token

    def user(self, token: Optional[str]) -> Optional[str]:
        session = self.sessions.get(token or "")
        account = self.account() if session else None
        if not account or session[0] < time.time() or session[1] != account["hash"]:
            return None
        return account["username"]

    def logout(self, token: Optional[str]) -> None:
        self.sessions.pop(token or "", None)


def write_private(path: Path, content: str) -> None:
    """Replace a file in one step, readable only by its owner."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.unlink(missing_ok=True)
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(content)
    os.replace(temporary, path)
