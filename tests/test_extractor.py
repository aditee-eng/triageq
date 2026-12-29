import json

import httpx
import pytest

from app import extractor
from app.config import settings


def fake_model(content, status=200):
    def handler(request):
        return httpx.Response(status, json={"choices": [{"message": {"content": content}}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "test-key")


async def test_keeps_only_catalogue_codes_without_repeats():
    reply = json.dumps({"symptoms": ["chest_pain", "made_up", "chest_pain", 7, "fever"]})
    assert await extractor.extract("x", fake_model(reply)) == ["chest_pain", "fever"]


@pytest.mark.parametrize("content,status", [
    ("not json", 200), ('{"other": 1}', 200), ('{"symptoms": "fever"}', 200), ("[]", 200), ("{}", 500),
])
async def test_bad_replies_become_unavailable(content, status):
    with pytest.raises(extractor.ExtractorUnavailable):
        await extractor.extract("x", fake_model(content, status))


def test_every_urgent_symptom_has_a_description():
    assert set(extractor.HINTS) == {s.code for s in extractor.CATALOG.values() if s.level}


async def test_no_key_is_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", None)
    with pytest.raises(extractor.ExtractorUnavailable):
        await extractor.extract("x")
