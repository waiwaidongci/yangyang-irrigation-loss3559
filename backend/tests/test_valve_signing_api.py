"""HTTP contract tests for the valve-ledger router (in-process service).

The new workflow store is process-local and needs no PostgreSQL/Redis; auth is
overridden so these tests run with the lightweight test runtime.  The module
skips itself if the full application import chain is unavailable.
"""
from __future__ import annotations

import pytest

pytest.importorskip("psycopg")

from fastapi.testclient import TestClient  # noqa: E402

from src.app import app  # noqa: E402
from src.principal import current_user  # noqa: E402
from src.services import valve_signing as signing_module  # noqa: E402
from src.services.valve_signing import ValveSigningService  # noqa: E402


ANALYST = {"id": "11111111-1111-4111-8111-111111111111", "username": "analyst", "role": "analyst"}
REVIEWER = {"id": "22222222-2222-4222-8222-222222222222", "username": "reviewer", "role": "reviewer"}
READER = {"id": "33333333-3333-4333-8333-333333333333", "username": "reader", "role": "reader"}

HELDOUT = [
    {"score": 1.0, "confirmed_loss": 0},
    {"score": 2.0, "confirmed_loss": 0},
    {"score": 4.0, "confirmed_loss": 1},
    {"score": 5.0, "confirmed_loss": 1},
    {"score": 7.0, "confirmed_loss": 1},
    {"score": 9.0, "confirmed_loss": 1},
]
LINES = [
    {"id": "V-01", "score": 9.0},
    {"id": "V-02", "score": 9.0},
    {"id": "V-03", "score": 6.0},
    {"id": "V-04", "score": 3.0},
    {"id": "V-05", "score": 1.0},
]


@pytest.fixture
def client(monkeypatch):
    service = ValveSigningService()
    monkeypatch.setattr(signing_module, "signing_service", service)
    app.dependency_overrides[current_user] = lambda: ANALYST
    # Deliberately do not enter the TestClient context: that would run the
    # lifespan which opens PostgreSQL/Redis and validates JWT settings.  The
    # new router is fully in-process and auth is overridden.
    test_client = TestClient(app)
    yield test_client
    app.dependency_overrides.clear()


def create_ledger(client, **overrides):
    payload = {"name": "greenway-valves-w32", "lines": LINES, "heldout": HELDOUT}
    payload.update(overrides)
    return client.post("/api/valve-ledgers", json=payload)


def test_openapi_exposes_workflow_routes(client):
    schema = client.get("/openapi.json").json()
    for path in (
        "/api/valve-ledgers",
        "/api/valve-ledgers/{ledger_id}/estimates",
        "/api/valve-ledgers/{ledger_id}/issues",
        "/api/valve-ledgers/{ledger_id}/issues/{batch_id}",
        "/api/valve-ledgers/{ledger_id}/events",
    ):
        assert path in schema["paths"]


def test_create_list_detail_and_calibrated_probabilities(client):
    response = create_ledger(client)
    assert response.status_code == 201, response.text
    ledger = response.json()
    ledger_id = ledger["id"]
    assert ledger["status"] == "active"
    probs = {line["id"]: line["probability"] for line in ledger["lines"]}
    assert probs["V-01"] == probs["V-02"]  # tied scores -> equal probability

    listing = client.get("/api/valve-ledgers").json()
    assert any(item["id"] == ledger_id for item in listing)

    detail = client.get(f"/api/valve-ledgers/{ledger_id}").json()
    assert detail["id"] == ledger_id
    assert detail["line_count"] if "line_count" in detail else True

    missing = client.get("/api/valve-ledgers/does-not-exist")
    assert missing.status_code == 404
    assert missing.json()["code"] == "ledger_missing"


def test_full_issue_estimate_halt_correct_flow_over_http(client):
    ledger_id = create_ledger(client).json()["id"]

    issue = client.post(f"/api/valve-ledgers/{ledger_id}/issues", json={"count": 2})
    assert issue.status_code == 201, issue.text
    batch = issue.json()["batch"]
    assert [item["line_id"] for item in batch["items"]] == ["V-01", "V-02"]
    batch_id = batch["id"]

    estimate = client.post(
        f"/api/valve-ledgers/{ledger_id}/estimates",
        json={"estimate": 2.5, "source": "spot_check", "record_ref": "SP-1"},
    )
    assert estimate.status_code == 201, estimate.text
    body = estimate.json()
    assert body["status"] == "active"
    assert body["reconciliation"]["ok"]
    assert abs(body["reconciliation"]["residual"]) < 1e-9

    batches = client.get(f"/api/valve-ledgers/{ledger_id}/issues").json()
    assert [b["id"] for b in batches] == [batch_id]
    read_back = client.get(f"/api/valve-ledgers/{ledger_id}/issues/{batch_id}")
    assert read_back.status_code == 200
    assert read_back.json()["items"] == batch["items"]

    events = client.get(f"/api/valve-ledgers/{ledger_id}/events").json()["events"]
    kinds = [event["kind"] for event in events]
    assert "batch.issued" in kinds and "estimate.posted" in kinds
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))

    # Impossible estimate -> recorded but halted; issuance becomes 409.
    bad = client.post(
        f"/api/valve-ledgers/{ledger_id}/estimates",
        json={"estimate": 99.0, "record_ref": "SP-BAD"},
    )
    assert bad.status_code == 201
    assert bad.json()["status"] == "halted"
    blocked = client.post(f"/api/valve-ledgers/{ledger_id}/issues", json={"count": 1})
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "signing_halted"

    # Corrected estimate -> recompute and reopen.
    bad_post_id = bad.json()["estimate_post"]["id"]
    corrected = client.post(
        f"/api/valve-ledgers/{ledger_id}/estimates",
        json={"estimate": 2.0, "correction_of": bad_post_id, "source": "correction"},
    )
    assert corrected.status_code == 201
    assert corrected.json()["status"] == "active"
    resumed = client.post(
        f"/api/valve-ledgers/{ledger_id}/issues",
        json={"line_ids": ["V-03"]},
    )
    assert resumed.status_code == 201, resumed.text


def test_reader_is_forbidden_from_mutations(client):
    app.dependency_overrides[current_user] = lambda: READER
    response = create_ledger(client)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"

    # Readers may still read ledgers created by another role via the service.
    service = signing_module.signing_service
    ledger = service.create(
        {"name": "x", "lines": LINES, "heldout": HELDOUT, "estimate": None,
         "estimate_source": "spot_check"},
        ANALYST["id"],
    )
    got = client.get(f"/api/valve-ledgers/{ledger['id']}")
    assert got.status_code == 200


def test_reviewer_can_post_estimates(client):
    app.dependency_overrides[current_user] = lambda: REVIEWER
    ledger_id = create_ledger(client).json()["id"]
    response = client.post(
        f"/api/valve-ledgers/{ledger_id}/estimates", json={"estimate": 1.0},
    )
    assert response.status_code == 201, response.text


def test_validation_errors(client):
    # Neither probabilities nor heldout -> 422.
    bad = client.post("/api/valve-ledgers", json={"lines": [{"id": "A", "score": 1.0}]})
    assert bad.status_code == 422

    # Duplicate ids -> 422.
    dup = create_ledger(client, lines=[
        {"id": "A", "score": 1.0, "probability": 0.1},
        {"id": "A", "score": 2.0, "probability": 0.2},
    ], heldout=[])
    assert dup.status_code == 422

    # Issue without selection -> 422.
    ledger_id = create_ledger(client).json()["id"]
    no_selection = client.post(f"/api/valve-ledgers/{ledger_id}/issues", json={})
    assert no_selection.status_code == 422

    # Unknown line at issue -> domain 404 mapped through the service.
    unknown = client.post(
        f"/api/valve-ledgers/{ledger_id}/issues", json={"line_ids": ["GHOST"]},
    )
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "line_missing"


def test_idempotency_key_replays_same_batch(client):
    ledger_id = create_ledger(client).json()["id"]
    headers = {"Idempotency-Key": "same-key"}
    first = client.post(
        f"/api/valve-ledgers/{ledger_id}/issues", json={"count": 1}, headers=headers,
    )
    second = client.post(
        f"/api/valve-ledgers/{ledger_id}/issues", json={"count": 1}, headers=headers,
    )
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["batch"]["id"] == second.json()["batch"]["id"]
    assert second.json().get("replayed") is True
