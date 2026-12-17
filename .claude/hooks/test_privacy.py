"""Check the privacy patterns: .venv/bin/python -m pytest .claude

Samples are made up and split, so this file passes its own check.
"""
import re

import pytest

from privacy import CREDENTIAL_FILE, CREDENTIALS, PERSONAL, find, repo_patterns

ALL = {**CREDENTIALS, **PERSONAL}


@pytest.mark.parametrize("text", [
    "eyJ" + "hbGciOiJIUzI1NiJ9." + "eyJpc3MiOiJhYmMifQ." + "c2lnbmF0dXJlLXg",
    "ghp_" + "a1B2" * 9,
    "-----BEGIN RSA " + "PRIVATE KEY-----",
    "http://admin:" + "hunter22@nas/",
    "api_key = " + "'abcd1234efgh'",
    '"password": ' + '"correct-horse"',
    "someone@" + "mailbox.pt",
    "http://192.168." + "7.20:8123",
    "aa:bb:cc:" + "dd:ee:01",
    "5YJ" + "3E1EA7KF000001",
    "38.71" + "234,-9.14" + "567",
])
def test_blocked(text):
    assert find(text, ALL)
    assert not find(f"{text}  # privacy: allow", ALL)


@pytest.mark.parametrize("text", [
    "user@example.com", "35083226+name@users.noreply.github.com", "git@github.com:org/repo.git",
    "actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd # v6.0.2", "127.0.0.1", "192.0.2.10",
    "homeassistant==2026.8.0", "0.13.354", "10.2000,10.3000", "token: str = ''", 'token="10.2000,10.2000"',
    'password = "${HA_PASSWORD}"', "def coords(token: str)", "12:30:45", "09:30:16-10:07:26", "0.8660254037844386",
])
def test_allowed(text):
    assert not find(text, ALL)


@pytest.mark.parametrize(("name", "blocked"), [
    (".env", True), ("x/.env.local", True), ("secrets.yaml", True), ("certs/server.pem", True), ("id_ed25519", True),
    (".env.example", False), ("const.py", False), ("docs/keys.md", False), ("strings.json", False),
])
def test_credential_files(name, blocked):
    assert bool(re.search(CREDENTIAL_FILE, name)) is blocked


@pytest.mark.parametrize(("name", "line", "blocked"), [
    ("a.yaml", "api_key: " + "abcd1234efgh", True), ("a.ini", "ha_token=" + "abcd1234efgh", True),
    ("a.yaml", "api_key: '" + "abcd1234efgh'", True), ("a.py", "api_key = '" + "abcd1234efgh'", True),
    ("a.yaml", "api_key: !secret my_api_key", False), ("a.yaml", "token: ${HA_TOKEN}", False),
    ("a.yaml", "persist-credentials: false", False), ("a.py", "password = new_password", False),
])
def test_values_by_file_type(name, line, blocked):
    assert bool(find(line, repo_patterns(name))) is blocked
