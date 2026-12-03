"""Security primitives: TOTP window and replay, passwords, tokens, step-up, sealing at rest."""
import json
import os
import sys
import time

import pyotp
import pytest
from cryptography.fernet import Fernet

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import acmereg, security  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"


@pytest.fixture()
def totp():
    return security.Totp(Fernet.generate_key().decode())


def test_totp_roundtrip(totp):
    blob = totp.encrypt(SECRET)
    assert totp.decrypt(blob) == SECRET
    assert isinstance(blob, bytes)


def test_current_code_is_accepted(totp):
    code = pyotp.TOTP(SECRET).now()
    step = totp.verify(SECRET, code, 0)
    assert step is not None and step > 0


def test_replay_is_refused(totp):
    code = pyotp.TOTP(SECRET).now()
    step = totp.verify(SECRET, code, 0)
    assert totp.verify(SECRET, code, step) is None, "a used code must not work twice"


def test_one_step_window_both_ways(totp):
    now = time.time()
    past = pyotp.TOTP(SECRET).at(now - 30)
    future = pyotp.TOTP(SECRET).at(now + 30)
    assert totp.verify(SECRET, past, 0) is not None
    assert totp.verify(SECRET, future, 0) is not None
    stale = pyotp.TOTP(SECRET).at(now - 300)
    assert totp.verify(SECRET, stale, 0) is None, "codes older than the window are refused"


@pytest.mark.parametrize("code", ["", "12345", "abcdef", "1234567", None])
def test_malformed_codes(totp, code):
    assert totp.verify(SECRET, code, 0) is None


def test_wrong_key_fails_closed(totp):
    blob = totp.encrypt(SECRET)
    other = security.Totp(Fernet.generate_key().decode())
    with pytest.raises(security.InvalidToken):
        other.decrypt(blob)


def test_password_hash_and_verify():
    digest = security.hash_password("correct horse battery")
    assert digest.startswith("$argon2id$")
    assert security.verify_password(digest, "correct horse battery") is True
    assert security.verify_password(digest, "wrong") is False
    assert security.verify_password(None, "anything") is False


def test_tokens_are_unique_and_hashed():
    first, second = security.new_token(), security.new_token()
    assert first != second
    assert len(security.token_hash(first)) == 64
    assert security.token_hash(first) == security.token_hash(first)
    assert security.token_hash(first) != security.token_hash(second)


def test_invite_hash_is_domain_separated():
    token = security.random_invite()
    assert security.invite_hash(token) != security.token_hash(token)


def test_stepup_deadline_is_twenty_minutes():
    now = 1_000_000.0
    assert security.stepup_deadline(now) == now + 20 * 60

# ------------------------------------------------------------------ sealed at rest

def test_a_sealed_value_round_trips_and_is_not_readable_in_the_row():
    key = Fernet.generate_key().decode()
    blob = security.seal(key, '{"username": "u", "password": "p"}')
    assert b"password" not in blob, "the payload must not be recognisable in the column"
    assert security.open_sealed(key, blob) == '{"username": "u", "password": "p"}'


def test_a_sealed_value_under_another_key_is_refused():
    blob = security.seal(Fernet.generate_key().decode(), "secret")
    with pytest.raises(security.InvalidToken):
        security.open_sealed(Fernet.generate_key().decode(), blob)


def test_the_adopt_stdin_shape_is_what_the_helper_documented():
    """`register --adopt` reads {name: {username, password, fulldomain, subdomain}} from stdin."""
    payload = acmereg.as_stdin({"a.planckly.com": {"fulldomain": "x.auth.acme-dns.io",
                                                   "username": "u", "password": "p"}})
    assert json.loads(payload)["a.planckly.com"]["fulldomain"] == "x.auth.acme-dns.io"
