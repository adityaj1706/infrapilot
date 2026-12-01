"""The prompt secret check, and the enqueue refusal.

Secret-shaped strings are built at runtime so no token-like literal is committed.
"""
from __future__ import annotations

import pytest

from app.runs import enqueue as enqueue_mod
from app.spec.secrets import find_secret, secret_message

AWS_KEY_ID = "AKIA" + "IOSFODNN7EXAMPL" + "E"  # AWS's documented example id
AWS_TEMP_ID = "ASIA" + "Z" * 16
PRIVATE_KEY = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEow..."
OPENSSH_KEY = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
GH_CLASSIC = "ghp_" + "a1B2" * 9
GH_FINE = "github_pat_" + "11ABCDEFG0" * 4


@pytest.mark.parametrize("prompt, kind", [
    (f"a bucket; my key is {AWS_KEY_ID}", "AWS access key ID"),
    (f"use {AWS_TEMP_ID} for the deploy", "AWS access key ID"),
    (f"here is the deploy key {PRIVATE_KEY}", "private key"),
    (OPENSSH_KEY, "private key"),
    (f"push with {GH_CLASSIC}", "GitHub token"),
    (f"token {GH_FINE}", "GitHub token"),
    ("a postgres db with password=hunter22", "password or secret value"),
    ("Database password: S3cr3t!x", "password or secret value"),
    ("set db_password = 'correct-horse'", "password or secret value"),
    ("client_secret: abcd1234", "password or secret value"),
    ("SECRET=xyz9", "password or secret value"),
])
def test_obvious_secrets_are_found(prompt, kind):
    assert find_secret(prompt) == kind


@pytest.mark.parametrize("prompt", [
    "a postgres database with a strong password policy",
    "set up secret management for the app",
    "store the database password in Secrets Manager",
    "rotate the password regularly; no secrets in code",
    "a bucket for the password-reset emails",
    "password: x",  # under 4 characters: too short to be taken as a credential
    "password:",
    "AKIA is the prefix AWS uses for key ids",
    "AKIA" + "SHORT1",  # too short to be a key id
    "ghp_short",
    "-----BEGIN CERTIFICATE-----",  # a certificate is public
    "A private S3 bucket called release-artifacts and a Postgres database.",
])
def test_normal_prompts_pass(prompt):
    assert find_secret(prompt) is None


def test_message_names_the_kind_never_the_value():
    kind = find_secret(f"password={'hunter22'}")
    msg = secret_message(kind)
    assert "password or secret value" in msg and "hunter22" not in msg


def test_enqueue_refuses_a_secret_before_touching_the_database(monkeypatch, capsys):
    def no_engine():
        raise AssertionError("must refuse before connecting")

    monkeypatch.setattr("app.core.db.make_engine", no_engine)
    assert enqueue_mod.main(["--prompt", f"a bucket, key {AWS_KEY_ID}"]) == 2
    err = capsys.readouterr().err
    assert "AWS access key ID" in err and AWS_KEY_ID not in err
