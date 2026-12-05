"""No recorded fixture may hold an Infracost API key.

Infracost keys look like `ico-` followed by 32 letters and digits. Recorded
tool output is copied from real runs, so this guards against pasting one in.
The pattern is deliberately looser (20+ characters) than the real format.
"""
import re
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
FIXTURES = BACKEND / "tests" / "fixtures"
RECORDED = BACKEND / "app" / "integrations" / "recorded"  # replay mode's recordings
INFRACOST_KEY = re.compile(r"ico-[A-Za-z0-9]{20,}")
FILES = sorted(p for d in (FIXTURES, RECORDED) for p in d.rglob("*") if p.is_file())


def key_like(text: str) -> list[str]:
    # Report only a short prefix, so a failing test never prints the key itself.
    return [m.group(0)[:8] + "..." for m in INFRACOST_KEY.finditer(text)]


def test_fixtures_exist():
    assert any(p.parent.name == "infracost" for p in FILES)
    assert any(p.parent == RECORDED for p in FILES)


@pytest.mark.parametrize("path", FILES, ids=[str(p.relative_to(BACKEND)) for p in FILES])
def test_fixture_has_no_infracost_key(path):
    assert key_like(path.read_text(errors="replace")) == []


@pytest.mark.parametrize("text", [
    "INFRACOST_API_KEY=ico-" + "aB3" * 11,
    '{"apiKey": "ico-' + "0" * 32 + '"}',
])
def test_detector_finds_a_key(text):
    found = key_like(text)
    assert found and all(len(f) == 11 for f in found)  # prefix only, never the whole key


@pytest.mark.parametrize("text", ["ico-short", "pico-", "the price is 0.023 per GB"])
def test_detector_ignores_ordinary_text(text):
    assert key_like(text) == []
