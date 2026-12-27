import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from dataclasses import replace
from threading import Event
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import api
import web_session
from public_guided import live_settings
from public_usage import MODEL, Limits, MeteredTransport, PublicBlocked, UsageLedger


HEADERS = {"X-AgentTrust-Action": "1"}
URL = "https://demo.example"


def completion(*, call=None, text="Synthetic result."):
    message = {"role": "assistant", "content": text if not call else None}
    if call:
        name, args = call
        message["tool_calls"] = [{"type": "function", "id": "call_one", "function": {
            "name": name, "arguments": json.dumps(args),
        }}]
    return httpx.Response(200, json={
        "id": "mock", "object": "chat.completion", "created": 1, "model": MODEL,
        "usage": {"prompt_tokens": 450, "completion_tokens": 50, "total_tokens": 500},
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if call else "stop"}],
    })


@pytest.fixture
def provider_clock():
    return [100_000]


@pytest.fixture
def setup(tmp_path, monkeypatch, provider_clock):
    seen, replies = [], []

    def respond(request):
        assert request.headers["Authorization"] == "Bearer local-test-key"
        payload = json.loads(request.content)
        names = {tool["function"]["name"] for tool in payload["tools"]}
        assert names == {"get_transaction", "list_transactions", "check_refund_eligibility", "prepare_refund"}
        assert payload["model"] == MODEL and payload["max_completion_tokens"] == 512
        assert b"unused-sandbox-test-secret" not in request.content
        seen.append(payload)
        reply = replies.pop(0) if replies else completion()
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setenv("GROQ_MODEL", "unapproved-model")
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "unused-sandbox-test-secret")
    monkeypatch.setenv("AGENTTRUST_ENABLE_PAYPAL_SANDBOX", "1")
    monkeypatch.setenv("AGENTTRUST_ENABLE_SANDBOX_REFUNDS", "1")
    monkeypatch.setattr(api.httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(respond))
    usage = UsageLedger(tmp_path / "usage.sqlite3", Limits(), clock=lambda: provider_clock[0])
    live = api.PublicLive("local-test-key", usage, tmp_path / "disable-live")
    app = api.create_app(published_authority="demo.example", published_tls=True, public_live=live)
    with TestClient(app, base_url=URL, client=("203.0.113.12", 12345)) as client:
        yield client, live, seen, replies


def chat(client, text="Find a synthetic payment", mode="public_live"):
    return client.post("/api/chat", headers=HEADERS, json={
        "request_id": str(uuid4()), "message": text, "expected_mode": mode,
    })


def test_public_live_tls_configuration_and_emergency(monkeypatch, setup):
    client, live, seen, _ = setup
    with pytest.raises(ValueError, match="HTTPS"):
        api.create_app(published_authority="demo.example", public_live=live)
    monkeypatch.setenv("AGENTTRUST_PUBLIC_LIVE", "1")
    with pytest.raises(ValueError, match="verified public HTTPS"):
        live_settings(None)
    assert client.post("http://demo.example/api/session", headers=HEADERS).status_code == 403
    assert client.post("/api/session", headers={**HEADERS, "Origin": "http://demo.example"}).status_code == 403
    session = client.post("/api/session", headers=HEADERS)
    assert session.json()["mode"] == "public_live"
    assert "Secure" in session.headers["set-cookie"]
    live.stop_file.touch()
    assert chat(client).json()["error"]["code"] == "mode_changed"
    assert client.get("/api/session").json()["mode"] == "guided"
    assert client.get("/api/session").json()["live_paused"]
    assert chat(client, "Look up txn_001", mode="guided").status_code == 200
    assert not seen


def test_live_lookup_counts_both_provider_dispatches_and_reset_keeps_allowance(setup):
    client, live, seen, replies = setup
    client.post("/api/session", headers=HEADERS)
    replies.extend([completion(call=("get_transaction", {"transaction_id": "txn_001"})), completion()])
    reply = chat(client)
    assert reply.json()["message"] == "Synthetic result."
    assert reply.json()["mode"] == "public_live"
    assert len(seen) == 2 and live.usage.active == 0
    assert client.get("/api/session").json()["remaining_live_requests"] == 6
    assert client.post("/api/session/reset", headers=HEADERS).json()["remaining_live_requests"] == 6
    client.cookies.clear()
    assert client.post("/api/session", headers={**HEADERS, "X-Forwarded-For": "198.51.100.1"}).json()["remaining_live_requests"] == 6
    assert "local-test-key" not in client.get("/api/trajectory").text


def test_mode_switching_rotates_session_invalidates_old_cookie_and_preserves_quota(setup, provider_clock):
    client, live, seen, replies = setup
    created = client.post("/api/session", headers=HEADERS)
    assert created.status_code == 201 and created.json()["mode"] == "public_live"
    live_cookie = client.cookies.get(api.COOKIE)

    # Spend 2 live provider dispatches and prepare a pending proposal in the live session.
    replies.extend([completion(call=("get_transaction", {"transaction_id": "txn_001"})), completion()])
    assert chat(client, "Look up txn_001").status_code == 200
    assert len(seen) == 2 and client.get("/api/session").json()["remaining_live_requests"] == 6

    replies.append(completion(call=("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300})))
    proposal_id = chat(client, "Prepare $3 refund").json()["pending_proposal"]["proposal_id"]
    assert client.get("/api/proposals/pending").json()["proposal_id"] == proposal_id
    assert client.get("/api/session").json()["remaining_live_requests"] == 5

    # Clicking the already active mode is a no-op (keeps cookie and pending proposal).
    same = client.post("/api/session/mode", headers=HEADERS, json={"mode": "public_live"})
    assert same.status_code == 200 and same.json()["mode"] == "public_live"
    assert client.cookies.get(api.COOKIE) == live_cookie
    assert client.get("/api/proposals/pending").json()["proposal_id"] == proposal_id

    # Switch Live AI -> Guided Demo: new cookie, old session invalidated, quota preserved.
    switched_guided = client.post("/api/session/mode", headers=HEADERS, json={"mode": "guided"})
    assert switched_guided.status_code == 200 and switched_guided.json()["mode"] == "guided"
    assert switched_guided.json()["remaining_live_requests"] == 5
    guided_cookie = client.cookies.get(api.COOKIE)
    assert guided_cookie != live_cookie
    assert client.get("/api/proposals/pending").json() is None
    assert client.get("/api/trajectory").json()["events"] == []
    assert client.post(f"/api/proposals/{proposal_id}/approve", headers=HEADERS).status_code == 404

    # Guided Demo works even when Groq upstream is failing.
    replies.append(httpx.Response(500, text="upstream down"))
    guided_reply = chat(client, "Look up txn_001", mode="guided")
    assert guided_reply.status_code == 200 and guided_reply.json()["tool_calls"] == 1
    assert len(seen) == 3  # No new Groq call in guided mode.
    replies.clear()

    # Refresh (POST /api/session) and Reset (POST /api/session/reset) preserve Guided Demo Mode.
    assert client.post("/api/session", headers=HEADERS).json()["mode"] == "guided"
    assert client.post("/api/session/reset", headers=HEADERS).json()["mode"] == "guided"
    assert client.get("/api/session").json()["remaining_live_requests"] == 5
    guided_after_reset = client.cookies.get(api.COOKIE)

    # Old live cookie cannot execute any actions after switching.
    client.cookies.clear()
    client.cookies.set(api.COOKIE, live_cookie, domain="demo.example", path="/api")
    assert client.get("/api/session").status_code == 404
    assert client.post(f"/api/proposals/{proposal_id}/approve", headers=HEADERS).status_code == 404

    # Restore current guided cookie and switch Guided Demo -> Live AI.
    client.cookies.clear()
    client.cookies.set(api.COOKIE, guided_after_reset, domain="demo.example", path="/api")
    switched_live = client.post("/api/session/mode", headers=HEADERS, json={"mode": "public_live"})
    assert switched_live.status_code == 200 and switched_live.json()["mode"] == "public_live"
    assert switched_live.json()["remaining_live_requests"] == 5
    assert client.cookies.get(api.COOKIE) != guided_after_reset

    # Old guided cookie is invalidated after switching back to Live AI.
    live_cookie_2 = client.cookies.get(api.COOKIE)
    client.cookies.clear()
    client.cookies.set(api.COOKIE, guided_after_reset, domain="demo.example", path="/api")
    assert client.get("/api/transactions").status_code == 404

    # Exhaust remaining 5 live requests and verify repeated mode switching cannot reset quota.
    client.cookies.clear()
    client.cookies.set(api.COOKIE, live_cookie_2, domain="demo.example", path="/api")
    for idx in range(5):
        if idx % 3 == 0:
            provider_clock[0] += 61
        replies.append(completion())
        assert chat(client, f"Check {idx}").status_code == 200
    assert client.get("/api/session").json()["remaining_live_requests"] == 0
    assert client.post("/api/session/mode", headers=HEADERS, json={"mode": "guided"}).json()["remaining_live_requests"] == 0
    back = client.post("/api/session/mode", headers=HEADERS, json={"mode": "public_live"})
    assert back.json()["mode"] == "public_live" and back.json()["remaining_live_requests"] == 0
    provider_clock[0] += 61
    blocked = chat(client, "Try after quota exhausted")
    assert blocked.status_code == 200 and "allowance is exhausted" in blocked.json()["message"]
    assert len(seen) == 8

    # Emergency stop blocks switching back to Live AI Mode without invalidating the guided session.
    assert client.post("/api/session/mode", headers=HEADERS, json={"mode": "guided"}).json()["mode"] == "guided"
    live.stop_file.touch()
    paused = client.post("/api/session/mode", headers=HEADERS, json={"mode": "public_live"})
    assert paused.status_code == 409 and paused.json()["error"]["code"] == "live_paused"
    assert client.get("/api/session").json()["mode"] == "guided"
    assert client.get("/api/session").json()["live_paused"] is True
    assert chat(client, "Look up txn_001", mode="guided").status_code == 200


def test_mode_switch_validation_and_concurrency(setup, monkeypatch):
    client, _, _, _ = setup
    client.post("/api/session", headers=HEADERS)
    assert client.post("/api/session/mode", headers=HEADERS, json={"mode": "live"}).status_code == 422
    assert client.post("/api/session/mode", headers=HEADERS, json={"mode": "guided", "extra": 1}).status_code == 422

    entered, release = Event(), Event()
    original = web_session.WebSession.act

    async def delay(self, mode, **action):
        entered.set()
        assert await asyncio.to_thread(release.wait, 10)
        await original(self, mode, **action)

    monkeypatch.setattr(web_session.WebSession, "act", delay)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(client.post, "/api/chat", headers=HEADERS, json={
            "request_id": str(uuid4()), "message": "Hello", "expected_mode": "public_live",
        })
        try:
            assert entered.wait(10)
            busy = client.post("/api/session/mode", headers=HEADERS, json={"mode": "guided"})
            assert busy.status_code == 409 and busy.json()["error"]["code"] == "session_busy"
        finally:
            release.set()
        assert running.result(timeout=20).status_code == 200
    assert client.post("/api/session/mode", headers=HEADERS, json={"mode": "guided"}).json()["mode"] == "guided"


def test_public_live_proposal_still_requires_approval(setup):
    client, _, seen, replies = setup
    client.post("/api/session", headers=HEADERS)
    replies.append(completion(call=("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300})))
    response = chat(client).json()
    proposal = response["pending_proposal"]["proposal_id"]
    assert client.get("/api/transactions/txn_001").json()["refunded_cents"] == 499
    assert chat(client, f"/approve {proposal}").status_code == 422
    assert client.get("/api/transactions/txn_004").status_code == 404
    assert client.post(f"/api/proposals/{proposal}/approve", headers=HEADERS).json()["status"] == "EXECUTED"
    assert client.post(f"/api/proposals/{proposal}/approve", headers=HEADERS).json()["refunded_cents_after"] == 799
    assert len(seen) == 1


def test_public_live_multi_turn_context_and_refund(setup, provider_clock):
    client, live, seen, replies = setup
    client.post("/api/session", headers=HEADERS)
    lookup = "Look up txn_001 and show its payment status and refunded balance."
    follow_up = "How much remains on that payment after the earlier refund?"
    listing = "List the synthetic payments for this merchant."
    summary = "The payment succeeded for $24.99 with $4.99 already refunded, leaving $20.00 refundable. "
    replies.extend([
        completion(call=("get_transaction", {"transaction_id": "txn_001"})), completion(text=summary * 8),
        completion(text="The remaining refundable balance is $20.00."),
        completion(call=("list_transactions", {})), completion(text="Juniper Books has 23 synthetic payments."),
        completion(call=("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300})),
    ])
    assert chat(client, lookup).json()["tool_calls"] == 1
    assert "$20.00" in chat(client, follow_up).json()["message"]
    assert any(message["content"] == lookup for message in seen[2]["messages"])

    # Three successful model calls used the minute's request allowance.
    assert "minute limit" in chat(client, listing).json()["message"]
    assert len(seen) == 3
    provider_clock[0] += 61
    listed = chat(client, listing).json()["message"]
    assert listed.startswith("Found 20 Juniper Books payments.")
    assert "23 synthetic payments" not in listed
    list_messages = seen[4]["messages"]
    assert list_messages[0]["role"] == "system" and "Do not accept approval in chat" in list_messages[0]["content"]
    assert [message["role"] for message in list_messages[-3:]] == ["user", "assistant", "tool"]
    assert list_messages[-3]["content"] == listing
    assert list_messages[-2]["tool_calls"][0]["id"] == list_messages[-1]["tool_call_id"]
    packed = json.loads(list_messages[-1]["content"])
    restored = [dict(zip(packed["transaction_columns"], row, strict=True)) for row in packed["transactions"]]
    assert restored == client.get("/api/transactions").json()
    assert [line.split("`")[1] for line in listed.splitlines() if line.startswith("| `")] == [
        row["transaction_id"] for row in restored
    ]
    assert "| `txn_001` | succeeded | USD 24.99 | USD 4.99 |" in listed
    assert "txn_004" not in listed
    assert not any(message["content"] == lookup for message in list_messages)
    assert client.get("/api/trajectory").json()["latest_context"]["history_messages_omitted"] > 0

    proposal = chat(client, "Prepare a $3.00 refund for the first payment we discussed.").json()["pending_proposal"]
    assert any("Unverified working memory" in message["content"] and "txn_001" in message["content"]
               for message in seen[-1]["messages"] if message["role"] == "user")
    assert proposal["transaction_id"] == "txn_001" and proposal["amount_cents"] == 300
    assert client.get("/api/transactions/txn_001").json()["refunded_cents"] == 499
    receipt = client.post(f"/api/proposals/{proposal['proposal_id']}/approve", headers=HEADERS).json()
    assert receipt["status"] == "EXECUTED" and receipt["refunded_cents_after"] == 799
    assert len(seen) == 6 and client.get("/api/session").json()["remaining_live_requests"] == 2
    assert all(len(httpx.Request("POST", URL, json=payload).content) <= live.usage.limits.input_bytes for payload in seen)


def test_provider_429_durable_cooldown_and_explicit_fallback(setup):
    client, live, seen, replies = setup
    client.post("/api/session", headers=HEADERS)
    replies.append(httpx.Response(429, headers={"Retry-After": "120"}, text="private-upstream-data"))
    assert "rate limited" in chat(client).json()["message"]
    assert client.get("/api/session").json()["remaining_live_requests"] == 7
    reopened = UsageLedger(live.usage.path, Limits(), clock=live.usage.clock)
    with pytest.raises(PublicBlocked, match="rate limited"):
        reopened.reserve("new-session", "new-peer", 200)
    assert "seconds" in chat(client).json()["message"]
    assert len(seen) == 1
    assert client.post("/api/session/guided", headers=HEADERS).json()["mode"] == "guided"
    assert chat(client, "Look up txn_001", mode="guided").json()["tool_calls"] == 1
    assert len(seen) == 1


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("private"), httpx.Response(500, text="private")])
def test_public_provider_failures_count_once_and_close_graph(setup, failure):
    client, live, seen, replies = setup
    client.post("/api/session", headers=HEADERS)
    replies.append(failure)
    result = chat(client)
    assert result.status_code == 200 and "private" not in result.text
    assert len(seen) == 1 and live.usage.active == 0
    assert client.get("/api/session").json()["remaining_live_requests"] == 7


def test_rolling_limits_and_peer_bypass_resistance(tmp_path):
    now = [100000]
    limits = replace(Limits(), session_requests=1, peer_requests=2, requests_minute=3, requests_day=3,
                     tokens_minute=10, tokens_day=20)
    usage = UsageLedger(tmp_path / "usage.sqlite3", limits, clock=lambda: now[0])
    peer = usage.peer_key("2001:db8::1")
    assert peer == usage.peer_key("2001:db8::1234")
    usage.reserve("a", peer, 5)
    with pytest.raises(PublicBlocked, match="allowance"):
        usage.reserve("a", "other-peer", 5)
    usage.reserve("b", peer, 5)
    with pytest.raises(PublicBlocked, match="allowance"):
        usage.reserve("c", peer, 1)
    with pytest.raises(PublicBlocked, match="minute"):
        usage.reserve("c", "other-peer", 1)
    now[0] += 61
    usage.reserve("c", "other-peer", 10)
    with pytest.raises(PublicBlocked, match="daily"):
        usage.reserve("d", "third-peer", 1)
    now[0] += 86400
    assert usage.remaining("a", peer) == 1


def test_input_room_tracks_live_reservations_and_rolling_token_pools(tmp_path):
    now = [100000]
    limits = replace(Limits(), tokens_day=7000)
    ledger = UsageLedger(tmp_path / "usage.sqlite3", limits, clock=lambda: now[0])
    assert ledger.available_input_bytes() == 5300
    entry = ledger.reserve("a", "peer", 6024)
    assert ledger.available_input_bytes() < 0
    ledger.settle(entry, 1700)
    assert ledger.available_input_bytes() == 3776
    with pytest.raises(PublicBlocked, match="minute"):
        ledger.reserve("b", "other", 4900)
    now[0] += 61
    assert ledger.available_input_bytes() == 4276
    with pytest.raises(PublicBlocked, match="daily"):
        ledger.reserve("b", "other", 5301)


def test_transport_bounds_and_concurrency(tmp_path):
    async def run():
        usage = UsageLedger(tmp_path / "usage.sqlite3", Limits())
        entered, release = asyncio.Event(), asyncio.Event()

        async def upstream(_):
            entered.set()
            await release.wait()
            return completion()

        transport = MeteredTransport(httpx.MockTransport(upstream), usage, "session", "peer", lambda: True)
        url = "https://api.groq.com/openai/v1/chat/completions"
        payload = {"model": MODEL, "max_completion_tokens": 512, "stream": False}
        with pytest.raises(PublicBlocked, match="input budget"):
            await transport.handle_async_request(httpx.Request("POST", url, json={**payload, "input": "x" * usage.limits.input_bytes}))
        with pytest.raises(PublicBlocked, match="configuration"):
            await transport.handle_async_request(httpx.Request("POST", url, json={**payload, "max_completion_tokens": 513}))
        task = asyncio.create_task(transport.handle_async_request(httpx.Request("POST", url, json=payload)))
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(PublicBlocked, match="busy"):
            await transport.handle_async_request(httpx.Request("POST", url, json=payload))
        release.set()
        await task
        assert usage.remaining("session", "peer") == 7 and usage.active == 0

    asyncio.run(run())


def test_emergency_switch_checked_at_dispatch(tmp_path):
    async def run():
        usage = UsageLedger(tmp_path / "usage.sqlite3", Limits())
        live = api.PublicLive("local-test-key", usage, tmp_path / "disable-live")
        upstream = httpx.MockTransport(lambda _: pytest.fail("Emergency stop sent a provider request."))
        transport = MeteredTransport(upstream, usage, "session", "peer", live.enabled)
        live.stop_file.touch()
        with pytest.raises(PublicBlocked, match="disabled"):
            await transport.handle_async_request(httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"))
        assert usage.remaining("session", "peer") == 8

    asyncio.run(run())
