"""Authentication for humans, agents and approvals.

One Ed25519 key pair. The gateway holds the private key; agents only need the
public key, so an agent can check a token but can never create one. The `aud`
claim keeps the three token kinds apart:
  session           a logged-in human (gateway only)
  agent:<name>      one A2A call to one agent, 60 seconds
  approval          permission to run ONE exact plan, 5 minutes, single use
"""
import hashlib
import json
import os
import time
import uuid

import jwt
import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import update

from .config import settings
from .db import User, session

ISSUER = "billops-gateway"
MAX_FAILURES, LOCK_SECONDS = 5, 15 * 60
_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash(uuid.uuid4().hex)  # equalises timing for unknown users


class AuthError(Exception):
    pass


# --------------------------------------------------------------------- keys
def ensure_keys() -> None:
    d = settings.secrets_dir
    d.mkdir(parents=True, exist_ok=True)
    if (d / "gateway.key").exists():
        return
    key = Ed25519PrivateKey.generate()
    fd = os.open(d / "gateway.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
    (d / "gateway.pub").write_bytes(
        key.public_key().public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo))


def _mint(aud: str, ttl: int, **claims) -> str:
    t = int(time.time())
    body = {"iss": ISSUER, "aud": aud, "iat": t, "exp": t + ttl, "jti": uuid.uuid4().hex, **claims}
    return jwt.encode(body, (settings.secrets_dir / "gateway.key").read_bytes(), algorithm="EdDSA")


def _verify(token: str, aud: str) -> dict:
    try:
        return jwt.decode(token, (settings.secrets_dir / "gateway.pub").read_bytes(),
                          algorithms=["EdDSA"], audience=aud, issuer=ISSUER,
                          options={"require": ["exp", "iat", "jti", "aud", "iss"]})
    except jwt.PyJWTError as e:
        raise AuthError(f"invalid {aud} token: {type(e).__name__}") from e


def mint_agent_token(agent: str) -> str:
    return _mint(f"agent:{agent}", 60)


def verify_agent_token(token: str, agent: str) -> dict:
    return _verify(token, f"agent:{agent}")


def mint_approval_token(incident_id: str, plan_hash: str, approvers: list[str], mode: str) -> str:
    return _mint("approval", 300, incident_id=incident_id, plan_hash=plan_hash,
                 approvers=approvers, mode=mode)


def verify_approval_token(token: str) -> dict:
    return _verify(token, "approval")


def mint_session(username: str) -> str:
    return _mint("session", 30 * 60, sub=username)


def verify_session(token: str) -> str:
    return _verify(token, "session")["sub"]


def plan_hash(plan: dict) -> str:
    """Fingerprint of exactly what will run. Any change voids the approval."""
    core = {k: plan[k] for k in ("incident_id", "action", "params", "affected_rows", "state_digest")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------- humans
def hash_password(pw: str) -> str:
    return _hasher.hash(pw)


def _fail(username: str) -> None:
    with session() as s:
        u = s.get(User, username, with_for_update=True)
        if u:
            u.failed_attempts += 1
            if u.failed_attempts >= MAX_FAILURES:
                u.locked_until, u.failed_attempts = time.time() + LOCK_SECONDS, 0


def _load(username: str) -> User | None:
    with session() as s:
        return s.get(User, username)


def check_password(username: str, password: str) -> User:
    u = _load(username)
    try:
        _hasher.verify(u.password_hash if u else _DUMMY_HASH, password)
        ok = u is not None and u.active
    except VerifyMismatchError:
        ok = False
    if u and u.locked_until > time.time():
        raise AuthError("account locked, try again later")
    if not ok:
        _fail(username)
        raise AuthError("wrong username or password")
    return u


def check_totp(username: str, code: str) -> None:
    """Step-up check at approval time. A code works once, even inside its window."""
    u = _load(username)
    if not u or not u.active:
        raise AuthError("unknown user")
    if u.locked_until > time.time():
        raise AuthError("account locked, try again later")
    totp, step = pyotp.TOTP(u.totp_secret), int(time.time()) // 30
    code = code.strip().replace(" ", "")
    match = next((st for st in (step - 1, step, step + 1)
                  if pyotp.utils.strings_equal(totp.at(st * 30), code)), None)
    if match is None:
        _fail(username)
        raise AuthError("wrong authenticator code")
    with session() as s:
        used = s.execute(update(User).where(User.username == username, User.last_totp_step < match)
                         .values(last_totp_step=match, failed_attempts=0)).rowcount
    if used != 1:
        raise AuthError("authenticator code already used, wait for the next one")
