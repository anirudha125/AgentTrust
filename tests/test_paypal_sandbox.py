import asyncio
import base64

import httpx
import pytest

import mcp_client
from mcp_client import open_payment_server
from paypal_sandbox import SANDBOX_TOOL, SandboxConfig, SandboxError, get_sandbox_capture
from web_session import GuidedModel, web_configuration


CONFIG = SandboxConfig("offline-client", "offline-secret", "TEST123")


def test_oauth_capture_and_minimal_result():
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.scheme == "https" and request.url.host == "api-m.sandbox.paypal.com"
        assert not request.url.query
        if request.url.path == "/v1/oauth2/token":
            assert request.method == "POST"
            assert request.headers["Authorization"] == "Basic " + base64.b64encode(b"offline-client:offline-secret").decode()
            assert request.content == b"grant_type=client_credentials"
            return httpx.Response(200, json={"access_token": "offline-token", "token_type": "Bearer"})
        assert request.method == "GET" and request.url.path == "/v2/payments/captures/TEST123"
        assert request.headers["Authorization"] == "Bearer offline-token"
        return httpx.Response(200, json={
            "status": "COMPLETED", "amount": {"value": "12.50", "currency_code": "USD"},
            "id": "TEST123", "payer": "private", "access_token": "offline-token", "secret": "offline-secret",
        })

    result = asyncio.run(get_sandbox_capture(CONFIG, transport=httpx.MockTransport(respond)))
    assert result == {"status": "COMPLETED", "amount": "12.50", "currency": "USD"}
    assert len(requests) == 2
    assert "offline-secret" not in repr(CONFIG)


def test_redirect_errors_and_host_injection_are_safe():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://api-m.paypal.com/v1/oauth2/token"}, text="offline-secret")

    transport = httpx.MockTransport(respond)
    with pytest.raises(SandboxError, match="Could not retrieve") as failure:
        asyncio.run(get_sandbox_capture(CONFIG, transport=transport))
    assert "offline-secret" not in str(failure.value)
    assert len(requests) == 1
    with pytest.raises(SandboxError, match="Invalid Sandbox"):
        asyncio.run(get_sandbox_capture(SandboxConfig("id", "secret", "../https://api-m.paypal.com"), transport=transport))
    assert len(requests) == 1


def test_mcp_tool_is_optional_and_requires_empty_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("PAYPAL_CLIENT_ID", "offline-client")
    monkeypatch.setenv("PAYPAL_CLIENT_SECRET", "offline-secret")
    monkeypatch.setenv("PAYPAL_SANDBOX_CAPTURE_ID", "TEST123")
    monkeypatch.setenv("AGENTTRUST_ENABLE_PAYPAL_SANDBOX", "1")
    monkeypatch.setenv("GROQ_API_KEY", "offline-api-key")
    monkeypatch.setattr("web_session.load_dotenv", lambda *args: pytest.fail("Public mode read credentials"))
    model, key, sandbox = web_configuration("guided")
    assert isinstance(model, GuidedModel) and not key and sandbox is None

    async def check():
        database = tmp_path / "payments.sqlite3"
        async with open_payment_server(database, sandbox=sandbox) as (session, tools):
            assert SANDBOX_TOOL not in tools
            reply = await session.call_tool(SANDBOX_TOOL, {})
            assert reply.isError and reply.structuredContent == {"error": "unknown_tool"}
        server = mcp_client.SERVER_SCRIPT
        probe = tmp_path / "mock_paypal_server.py"
        probe.write_text(
            "import functools, os, runpy, sys\nimport httpx\n"
            "assert 'GROQ_API_KEY' not in os.environ\n"
            f"sys.path.insert(0, {str(server.parent)!r})\n"
            "import paypal_sandbox\n"
            "def reply(request):\n"
            "    assert request.url.host == 'api-m.sandbox.paypal.com'\n"
            "    if request.method == 'POST':\n"
            "        return httpx.Response(200, json={'access_token': 'offline-token'})\n"
            "    return httpx.Response(200, json={'status': 'COMPLETED', 'amount': {'value': '12.50', 'currency_code': 'USD'}, 'private': 'offline-secret'})\n"
            "paypal_sandbox.get_sandbox_capture = functools.partial(paypal_sandbox.get_sandbox_capture, transport=httpx.MockTransport(reply))\n"
            f"runpy.run_path({str(server)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(mcp_client, "SERVER_SCRIPT", probe)
        async with open_payment_server(database, sandbox=CONFIG) as (session, tools):
            assert SANDBOX_TOOL in tools
            reply = await session.call_tool(SANDBOX_TOOL, {"capture_id": "OTHER"})
            assert reply.isError and reply.structuredContent == {"error": "invalid_arguments"}
            reply = await session.call_tool(SANDBOX_TOOL, {})
            assert not reply.isError
            assert reply.structuredContent == {"status": "COMPLETED", "amount": "12.50", "currency": "USD"}

    asyncio.run(check())
