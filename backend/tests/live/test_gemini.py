"""One real Gemini call (marker: llm). Skipped without LLM_API_KEY.

    make test-llm
"""
from __future__ import annotations

import pytest

from app.core.settings import Settings
from app.integrations.llm import make_client
from app.spec.parser import parse_prompt

pytestmark = pytest.mark.llm


@pytest.fixture
def client():
    try:
        settings = Settings(database_url="postgresql://unused")  # reads LLM_* from env or .env
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"settings unavailable: {exc}")
    if settings.llm_provider != "gemini" or settings.llm_api_key is None \
            or not settings.llm_api_key.get_secret_value().strip():
        pytest.skip("LLM_PROVIDER=gemini and LLM_API_KEY not set")
    return make_client(settings)


def test_real_gemini_parses_a_bucket_request(client):
    spec = parse_prompt("A private S3 bucket named quarterly-reports in eu-west-1.", client)
    assert [b.name for b in spec.buckets] == ["quarterly-reports"]
    assert spec.region == "eu-west-1"
    assert spec.buckets[0].public_read is False
    assert "/region" in spec.explicit
