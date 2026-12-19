import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt

from .db import Identity

_N, _R, _P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    _, salt, digest = stored.split("$")
    actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=_N, r=_R, p=_P)
    return hmac.compare_digest(actual, base64.b64decode(digest))


# Checked when the account does not exist, so that case takes as long as a wrong password.
DUMMY_HASH = hash_password(secrets.token_hex(16))


def issue_token(who: Identity, secret: str, minutes: int) -> str:
    """The token says who is calling. What they may do is looked up in Postgres on every request."""
    claims = {"sub": str(who.user_id), "firm": str(who.firm_id), "exp": datetime.now(UTC) + timedelta(minutes=minutes)}
    return jwt.encode(claims, secret, algorithm="HS256")


def read_token(token: str, secret: str) -> Identity:
    claims = jwt.decode(token, secret, algorithms=["HS256"], options={"require": ["exp", "sub", "firm"]})
    return Identity(firm_id=UUID(claims["firm"]), user_id=UUID(claims["sub"]))
