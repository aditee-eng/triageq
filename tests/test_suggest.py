from app import extractor
from tests.test_visits import nurse  # noqa: F401  (fixture)


async def test_suggestions_have_labels(client, nurse, monkeypatch):  # noqa: F811
    async def fake(complaint, client=None):
        return ["chest_pain"]

    monkeypatch.setattr(extractor, "extract", fake)
    r = await client.post("/triage/suggest-symptoms", json={"complaint": "seene mein dard"}, headers=nurse)
    assert r.json() == {"available": True, "suggestions": [
        {"code": "chest_pain", "label": "Chest pain (possible cardiac cause)"}]}


async def test_model_failure_is_not_an_error(client, nurse, monkeypatch):  # noqa: F811
    async def down(complaint, client=None):
        raise extractor.ExtractorUnavailable("down")

    monkeypatch.setattr(extractor, "extract", down)
    r = await client.post("/triage/suggest-symptoms", json={"complaint": "x"}, headers=nurse)
    assert r.status_code == 200 and r.json() == {"available": False, "suggestions": []}


async def test_needs_login(client):
    r = await client.post("/triage/suggest-symptoms", json={"complaint": "x"})
    assert r.status_code == 401
