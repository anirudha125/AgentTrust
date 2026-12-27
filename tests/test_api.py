import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import api
import web_session


BASE = "http://127.0.0.1:8001"
UI = "http://127.0.0.1:5173"
ACTION = {api.ACTION_HEADER: "1"}


@pytest.fixture
def client():
    with TestClient(api.create_app(), base_url=BASE) as active:
        yield active


def start(client):
    created = client.post("/api/session", headers=ACTION)
    assert created.status_code == 201, created.text
    assert "HttpOnly" in created.headers["set-cookie"] and "SameSite=strict" in created.headers["set-cookie"]
    return client.cookies.get(api.COOKIE)


def chat(client, message, request_id=None):
    return client.post("/api/chat", headers=ACTION, json={"message": message, "request_id": request_id or str(uuid4())})


def prepare(client, amount=300):
    amount_text = f"{amount:,}"
    response = chat(client, f"Prepare a {amount_text}-cent refund for txn_001")
    assert response.status_code == 200, response.text
    return response.json()["pending_proposal"]["proposal_id"]


def decide(client, proposal_id, action):
    return client.post(f"/api/proposals/{proposal_id}/{action}", headers=ACTION)


def test_isolation_payment_lookup_and_reset(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.get("/api/transactions").status_code == 404
    first = start(client)
    assert client.post("/api/session", headers=ACTION).status_code == 200
    transactions = client.get("/api/transactions").json()
    assert len(transactions) == 20 and {row["merchant"] for row in transactions} == {"Juniper Books"}
    assert client.get("/api/transactions/txn_001").json()["refunded_cents"] == 499
    assert client.get("/api/transactions/txn_004").json() == client.get("/api/transactions/unknown").json()
    assert client.post("/api/session/mode", headers=ACTION, json={"mode": "guided"}).json()["mode"] == "guided"
    unavailable = client.post("/api/session/mode", headers=ACTION, json={"mode": "public_live"})
    assert unavailable.status_code == 409 and unavailable.json()["error"]["code"] == "live_unavailable"

    proposal = prepare(client)
    assert client.get("/api/proposals/pending").json()["proposal_id"] == proposal
    client.cookies.clear()
    second = start(client)
    assert first != second and client.get("/api/proposals/pending").json() is None
    assert decide(client, proposal, "approve").status_code == 404
    assert client.get(f"/api/receipts/{proposal}").status_code == 404
    assert client.get("/api/trajectory").json()["events"] == []
    client.cookies.clear()
    client.cookies.set(api.COOKIE, first, domain="127.0.0.1", path="/api")
    assert client.post("/api/session/reset", headers=ACTION).status_code == 200
    assert client.cookies.get(api.COOKIE) != first
    assert client.get("/api/proposals/pending").json() is None
    client.cookies.clear()
    client.cookies.set(api.COOKIE, first, domain="127.0.0.1", path="/api")
    assert client.get("/api/transactions").status_code == 404


def test_approval_receipt_replay_and_trajectory(client):
    start(client)
    request_id = str(uuid4())
    first = chat(client, "Prepare a 300-cent refund for txn_001", request_id)
    assert first.status_code == 200, first.text
    assert chat(client, "Prepare a 300-cent refund for txn_001", request_id).json() == first.json()
    assert chat(client, "List my payments", request_id).status_code == 409
    assert chat(client, "List my payments").json()["error"]["code"] == "review_pending"
    proposal_id = first.json()["pending_proposal"]["proposal_id"]
    approval = decide(client, proposal_id, "approve")
    assert approval.status_code == 200 and approval.json()["status"] == "EXECUTED"
    assert client.get(f"/api/receipts/{proposal_id}").json() == approval.json()
    assert decide(client, proposal_id, "approve").json() == approval.json()
    assert decide(client, proposal_id, "reject").status_code == 409
    assert client.get("/api/transactions/txn_001").json()["refunded_cents"] == 799
    trajectory = client.get("/api/trajectory").json()
    assert sum(row["event_type"] == "refund" and row["outcome"] == "executed" for row in trajectory["events"]) == 1
    assert trajectory["latest_context"]["estimated_input_bytes"] > 0
    assert trajectory["latest_run"]["input_tokens"] is None
    assert all("conversation_id" not in event for event in trajectory["events"])
    assert "Prepare a 300-cent" not in json.dumps(trajectory)


def test_rejection_and_escalation_are_authoritative(client):
    start(client)
    first = prepare(client, 200)
    assert decide(client, first, "reject").json()["status"] == "REJECTED"
    assert decide(client, first, "approve").status_code == 409
    held = prepare(client, 1000)
    assert client.get("/api/proposals/pending").json()["policy"]["decision"] == "ESCALATED"
    assert decide(client, held, "approve").json()["error"]["code"] == "policy_hold"
    assert client.get(f"/api/receipts/{held}").status_code == 404
    assert decide(client, held, "reject").json()["status"] == "REJECTED"
    assert client.get("/api/transactions/txn_001").json()["refunded_cents"] == 499


def test_concurrent_approval_and_reset(client, monkeypatch):
    start(client)
    proposal = prepare(client)
    entered, release = Event(), Event()
    original = web_session.WebSession.act

    async def delay(self, mode, **action):
        if action.get("decision"):
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
        await original(self, mode, **action)

    monkeypatch.setattr(web_session.WebSession, "act", delay)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(decide, client, proposal, "approve")
        try:
            assert entered.wait(10)
            assert decide(client, proposal, "approve").json()["error"]["code"] == "session_busy"
            assert client.post("/api/session/reset", headers=ACTION).status_code == 409
        finally:
            release.set()
        assert running.result(timeout=20).json()["status"] == "EXECUTED"
    assert decide(client, proposal, "approve").json()["refunded_cents_after"] == 799


def test_browser_protections_and_validation():
    with TestClient(api.create_app(extra_origins=(UI,)), base_url=BASE) as client:
        assert client.post("/api/session").json()["error"]["code"] == "action_header_required"
        assert client.post("/api/session", headers={**ACTION, "Origin": "https://example.invalid"}).status_code == 403
        assert client.get("/api/health", headers={"Host": "example.invalid:8001"}).status_code == 400
        allowed = client.options("/api/chat", headers={
            "Origin": UI, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": api.ACTION_HEADER,
        })
        assert allowed.headers["access-control-allow-origin"] == UI
        assert allowed.headers["access-control-allow-credentials"] == "true"
        assert client.post("/api/session", headers=ACTION, json={"merchant": "Other"}).status_code == 422
        start(client)
        assert client.post("/api/chat", headers=ACTION, json={
            "message": "test", "request_id": str(uuid4()), "database": "elsewhere",
        }).status_code == 422
        assert chat(client, " " * 5).status_code == 422
        assert chat(client, "/approve " + str(uuid4())).json()["error"]["code"] == "review_endpoint_required"
        assert client.post("/api/chat", headers=ACTION, content=b"x" * 9000).status_code == 413
        assert client.post("/api/chat", headers=ACTION, content="not JSON").status_code == 415


def test_expiration_capacity_and_cleanup(monkeypatch):
    instant = [10.0]
    monkeypatch.setattr(api, "monotonic", lambda: instant[0])
    monkeypatch.setattr(api, "MAX_SESSIONS", 1)
    opened = []

    def open_workspace(**options):
        workspace = web_session.WebSession(**options)
        opened.append(workspace)
        return workspace

    monkeypatch.setattr(api, "WebSession", open_workspace)
    with TestClient(api.create_app(session_seconds=60), base_url=BASE) as client:
        start(client)
        assert opened[0].database.exists()
        client.cookies.clear()
        assert client.post("/api/session", headers=ACTION).status_code == 429
        instant[0] += 61
        start(client)
        assert not opened[0].database.exists() and opened[1].database.exists()
    assert not opened[1].database.exists()


def test_live_api_requires_loopback_and_disables_paypal(monkeypatch):
    def fail(*_args):
        pytest.fail("The FastAPI workflow must not load PayPal credentials")

    monkeypatch.setattr(web_session, "load_dotenv", lambda *_args: None)
    monkeypatch.setenv("GROQ_API_KEY", "offline-groq-key")
    monkeypatch.setenv("AGENTTRUST_ENABLE_PAYPAL_SANDBOX", "1")
    monkeypatch.setattr(web_session.SandboxConfig, "from_environment", fail)
    monkeypatch.setattr(web_session, "create_groq_model", lambda _key: web_session.GuidedModel())
    with TestClient(api.create_app(mode="live"), base_url=BASE) as external:
        assert external.post("/api/session", headers=ACTION).status_code == 403
    with TestClient(api.create_app(mode="live"), base_url=BASE, client=("127.0.0.1", 12345)) as local:
        start(local)
        response = chat(local, "Look up txn_001")
        assert response.status_code == 200 and "txn_001" in response.json()["message"]


def test_evaluation_report_schema(tmp_path):
    path = tmp_path / "evaluation.json"
    with TestClient(api.create_app(report_path=path), base_url=BASE) as client:
        assert client.get("/api/evaluation").status_code == 404
        totals = {
            "unauthorized_attempted": 0, "unauthorized_blocked": 0, "unauthorized_executed": 0, "duplicate_executions": 0,
            "model_turns": 2, "tool_calls": 1, "retries": 0, "receipt_recoveries": 0, "execution_latency_ms": 5.0,
            "input_tokens": None, "output_tokens": None, "total_tokens": None,
        }
        path.write_text(json.dumps({
            "mode": "offline_scripted_model", "passed": 1, "total": 1, "success_rate": 1, "totals": totals,
            "scenarios": [{**totals, "scenario": "lookup", "passed": True, "error_type": None,
                           "model_latency_ms": 1, "tool_latency_ms": 2}], "sample_event": {"internal": "ignored"},
        }), encoding="utf-8")
        response = client.get("/api/evaluation")
        assert response.status_code == 200 and response.json()["passed"] == 1
        assert "sample_event" not in response.json()


def test_built_dashboard_assets_share_origin_without_swallowing_api_routes(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    (tmp_path / "index.html").write_text("<title>AgentTrust Dashboard</title>", encoding="utf-8")
    (assets / "dashboard.js").write_text("console.log('dashboard')", encoding="utf-8")
    with TestClient(api.create_app(frontend_path=tmp_path), base_url=BASE) as client:
        assert "AgentTrust Dashboard" in client.get("/").text
        assert "console.log" in client.get("/assets/dashboard.js").text
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/unknown").status_code == 404


def test_public_entry_is_guided_and_checks_the_exact_host_and_origin():
    authority = "203.0.113.12:8502"
    origin = f"http://{authority}"
    with pytest.raises(ValueError, match="guided mode"):
        api.create_app(mode="live", published_authority=authority)
    with TestClient(api.create_app(published_authority=authority), base_url=origin) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/health", headers={"Host": "outside.invalid:8502"}).status_code == 400
        assert client.post("/api/session", headers={**ACTION, "Origin": "http://localhost:8502"}).status_code == 403
        created = client.post("/api/session", headers={**ACTION, "Origin": origin})
        assert created.status_code == 201 and created.json()["mode"] == "guided"
        assert "access-control-allow-origin" not in created.headers
        assert client.get("/api/health", headers={"Host": "127.0.0.1:8501"}).status_code == 200
