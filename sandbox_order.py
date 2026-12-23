"""Operator-only utility for creating and capturing a $5 USD Sandbox order."""

import asyncio
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from dotenv import dotenv_values, set_key

from paypal_sandbox import SANDBOX_HOST, SandboxError, request_sandbox_token


ENV_FILE = Path(__file__).with_name(".env")
AMOUNT = {"currency_code": "USD", "value": "5.00"}
RESOURCE_ID = re.compile(r"[A-Za-z0-9]{1,64}")


def buyer_approval_url(order: dict, order_id: str) -> str:
    for link in order["links"]:
        if link.get("rel") not in {"approve", "payer-action"} or link.get("method") != "GET":
            continue
        url = link["href"]
        address = urlsplit(url)
        if (
            address.scheme == "https"
            and address.netloc == "www.sandbox.paypal.com"
            and address.path == "/checkoutnow"
            and parse_qs(address.query).get("token") == [order_id]
            and not address.fragment
        ):
            return f"https://www.sandbox.paypal.com/checkoutnow?token={order_id}"
    raise SandboxError("PayPal did not return a recognized Sandbox buyer approval URL.")


def completed_capture_id(order: dict, order_id: str) -> str:
    units = order["purchase_units"]
    if order.get("id") != order_id or len(units) != 1:
        raise SandboxError("The capture response did not match the created order.")
    captures = units[0]["payments"]["captures"]
    if len(captures) != 1:
        raise SandboxError("Expected exactly one capture for this Sandbox order.")
    capture = captures[0]
    capture_id = capture["id"]
    if (
        capture.get("status") != "COMPLETED"
        or capture.get("amount") != AMOUNT
        or not RESOURCE_ID.fullmatch(capture_id)
        or capture_id == order_id
    ):
        raise SandboxError("PayPal did not confirm a completed $5.00 USD capture.")
    return capture_id


async def create_and_capture(
    env_file: Path = ENV_FILE, *, transport: httpx.AsyncBaseTransport | None = None,
) -> str | None:
    settings = dotenv_values(env_file, interpolate=False)
    client_id = (settings.get("PAYPAL_CLIENT_ID") or "").strip()
    secret = (settings.get("PAYPAL_CLIENT_SECRET") or "").strip()
    if not client_id or not secret:
        raise SandboxError("Set PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET in the local .env file.")

    stage = "authenticate against"
    try:
        async with httpx.AsyncClient(
            base_url=SANDBOX_HOST, timeout=25, follow_redirects=False, trust_env=False, transport=transport,
        ) as client:
            token = await request_sandbox_token(client, client_id, secret)
            client.headers.update({"Authorization": f"Bearer {token}"})
            stage = "create an order in"
            created = await client.post(
                "/v2/checkout/orders", headers={"PayPal-Request-Id": str(uuid4())},
                json={"intent": "CAPTURE", "purchase_units": [{"amount": AMOUNT}]},
            )
            created.raise_for_status()
            order = created.json()
            order_id = order["id"]
            if not RESOURCE_ID.fullmatch(order_id):
                raise ValueError
            approval_url = buyer_approval_url(order, order_id)
            print(f"Sandbox buyer approval for $5.00 USD\n{approval_url}", flush=True)
            print("Approve using your Sandbox personal buyer account. Then type CAPTURE to continue.", flush=True)
            try:
                confirmation = input("Sandbox approval> ").strip()
            except (EOFError, KeyboardInterrupt):
                return None
            if confirmation != "CAPTURE":
                return None

            stage = "capture the approved order in"
            captured = await client.post(
                f"/v2/checkout/orders/{order_id}/capture", json={},
                headers={"PayPal-Request-Id": str(uuid4()), "Prefer": "return=representation"},
            )
            captured.raise_for_status()
            capture_id = completed_capture_id(captured.json(), order_id)
    except httpx.HTTPStatusError as error:
        raise SandboxError(f"Could not {stage} PayPal Sandbox (HTTP {error.response.status_code}).") from None
    except (httpx.RequestError, ValueError, KeyError, TypeError, AttributeError):
        raise SandboxError(f"Could not {stage} PayPal Sandbox.") from None

    try:
        set_key(str(env_file), "PAYPAL_SANDBOX_CAPTURE_ID", capture_id, quote_mode="never")
    except OSError:
        raise SandboxError(f"Capture {capture_id} completed. Saving it to .env failed.") from None
    return capture_id


def main() -> int:
    try:
        capture_id = asyncio.run(create_and_capture())
    except SandboxError as error:
        print(error, flush=True)
        return 1
    if capture_id is None:
        print("Stopped before capture.", flush=True)
        return 1
    print(f"Completed $5.00 USD Sandbox capture. Saved capture ID {capture_id} to .env.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
