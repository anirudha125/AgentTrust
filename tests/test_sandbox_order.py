import asyncio
import json

import httpx
import pytest
from dotenv import dotenv_values

from paypal_sandbox import SandboxError
from sandbox_order import create_and_capture


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# local settings\nPAYPAL_CLIENT_ID=offline-id\nPAYPAL_CLIENT_SECRET=offline-secret\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("confirmation", ["CAPTURE", "cancel"])
def test_capture_requires_confirmation_and_saves_capture_id(env_file, monkeypatch, capsys, confirmation):
    seen = []

    def respond(request):
        assert request.url.host == "api-m.sandbox.paypal.com"
        assert request.method == "POST"
        seen.append(request.url.path)
        if len(seen) == 1:
            assert request.url.path == "/v1/oauth2/token"
            return httpx.Response(200, json={"access_token": "offline-token"})
        assert request.headers["Authorization"] == "Bearer offline-token"
        assert request.headers["PayPal-Request-Id"]
        if len(seen) == 2:
            assert request.url.path == "/v2/checkout/orders"
            assert json.loads(request.content) == {
                "intent": "CAPTURE", "purchase_units": [{"amount": {"currency_code": "USD", "value": "5.00"}}],
            }
            return httpx.Response(201, json={"id": "ORDER123", "links": [{
                "rel": "approve", "method": "GET", "href": "https://www.sandbox.paypal.com/checkoutnow?token=ORDER123",
            }]})
        assert request.url.path == "/v2/checkout/orders/ORDER123/capture"
        return httpx.Response(201, json={"id": "ORDER123", "purchase_units": [{"payments": {"captures": [{
            "id": "CAPTURE456", "status": "COMPLETED", "amount": {"currency_code": "USD", "value": "5.00"},
        }]}}]})

    def confirm(_):
        assert len(seen) == 2
        return confirmation

    monkeypatch.setattr("builtins.input", confirm)
    result = asyncio.run(create_and_capture(env_file, transport=httpx.MockTransport(respond)))
    expected = "CAPTURE456" if confirmation == "CAPTURE" else None
    assert result == expected
    settings = dotenv_values(env_file)
    assert settings.get("PAYPAL_SANDBOX_CAPTURE_ID") == expected
    assert settings["PAYPAL_CLIENT_SECRET"] == "offline-secret"
    assert len(seen) == (3 if expected else 2)
    output = capsys.readouterr().out
    assert "https://www.sandbox.paypal.com/checkoutnow?token=ORDER123" in output
    assert "offline-token" not in output and "offline-secret" not in output


def test_rejects_production_approval_link_without_prompting(env_file, monkeypatch):
    def respond(request):
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "offline-token"})
        return httpx.Response(201, json={"id": "ORDER123", "links": [{
            "rel": "approve", "method": "GET", "href": "https://www.paypal.com/checkoutnow?token=ORDER123",
        }]})

    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("Unsafe approval URL reached the prompt"))
    with pytest.raises(SandboxError, match="recognized Sandbox"):
        asyncio.run(create_and_capture(env_file, transport=httpx.MockTransport(respond)))
    assert "PAYPAL_SANDBOX_CAPTURE_ID" not in dotenv_values(env_file)
