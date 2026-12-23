"""Private CLI-only PayPal Sandbox proposals, submission, and reconciliation."""

import json
import re
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
from mcp.types import CallToolResult, Tool

from paypal_sandbox import SANDBOX_HOST, SandboxConfig, SandboxError, request_sandbox_token
from refund_policy import DENIED, STANDARD_REVIEW, PolicyDecision, RefundPolicy, evaluate_refund_policy
from refunds import HumanRefundDecision, RefundProposal, RefundRequest
from trajectory import Trajectory, record, record_policy
from transactions import Transaction, connect_readonly


MERCHANT = "PayPal Sandbox"
PREPARE_TOOL = Tool(
    name="prepare_sandbox_refund",
    description="Propose a partial refund of the configured PayPal Sandbox capture for private human review.",
    inputSchema={"type": "object", "additionalProperties": False, "required": ["amount_cents"],
                 "properties": {"amount_cents": {"type": "integer", "minimum": 1}}},
)
PROVIDER_ID = re.compile(r"[A-Za-z0-9]{1,64}")
PROVIDER_STATUS = {"COMPLETED": "COMPLETED", "PENDING": "PROVIDER_PENDING", "FAILED": "FAILED", "CANCELLED": "FAILED"}


@dataclass(frozen=True)
class SandboxRefund(RefundRequest):
    request_id: str = ""
    payload: str = ""
    refund_id: str | None = None
    provider_status: str | None = None


def initialize_sandbox_ledger(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS payment_store (singleton INTEGER PRIMARY KEY, store_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sandbox_refunds (
                proposal_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, capture_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK(amount_cents > 0), currency TEXT NOT NULL CHECK(currency = 'USD'),
                policy TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('PENDING', 'REJECTED', 'FAILED', 'UNCERTAIN',
                                                     'PROVIDER_PENDING', 'COMPLETED')),
                attempted INTEGER NOT NULL DEFAULT 0 CHECK(attempted IN (0, 1)),
                refund_id TEXT UNIQUE, provider_status TEXT, reason TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            ) STRICT;
            CREATE UNIQUE INDEX IF NOT EXISTS one_sandbox_review_per_thread
            ON sandbox_refunds(thread_id) WHERE status = 'PENDING';
            CREATE UNIQUE INDEX IF NOT EXISTS one_sandbox_submission_per_capture
            ON sandbox_refunds(capture_id) WHERE attempted = 1;
            CREATE TRIGGER IF NOT EXISTS immutable_sandbox_intent
            BEFORE UPDATE OF proposal_id, thread_id, capture_id, amount_cents, currency, policy, request_id, payload
            ON sandbox_refunds BEGIN SELECT RAISE(ABORT, 'Sandbox refund intent is immutable'); END;
        """)
        db.execute("INSERT OR IGNORE INTO payment_store VALUES (1, ?)", (str(uuid4()),))


def usd_cents(amount: dict) -> int:
    value = amount["value"]
    if amount["currency_code"] != "USD" or not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,2})?", value):
        raise ValueError("Expected a USD amount.")
    dollars, _, cents = value.partition(".")
    return int(dollars) * 100 + int(cents.ljust(2, "0"))


def display_refund(request: SandboxRefund) -> str:
    status = request.status if request.status != "PROVIDER_PENDING" else "PENDING"
    text = (f"PayPal Sandbox | {status} | {request.proposal.amount_cents} cents {request.proposal.currency}"
            f" | proposal {request.proposal.proposal_id} | capture {request.proposal.transaction_id}")
    if request.refund_id:
        text += f" | refund {request.refund_id}"
    if request.provider_status:
        text += f" | provider {request.provider_status}"
    if request.reason:
        text += f" | {request.reason}"
    return text


class SandboxRefunds:
    def __init__(self, path: Path, config: SandboxConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        if not PROVIDER_ID.fullmatch(config.capture_id):
            raise SandboxError("Invalid configured Sandbox capture.")
        self.path, self.config, self.transport = path, config, transport
        initialize_sandbox_ledger(path)

    @asynccontextmanager
    async def authorized_client(self):
        async with httpx.AsyncClient(base_url=SANDBOX_HOST, timeout=6, follow_redirects=False,
                                     trust_env=False, transport=self.transport) as client:
            token = await request_sandbox_token(client, self.config.client_id, self.config.client_secret)
            client.headers["Authorization"] = f"Bearer {token}"
            yield client

    async def payment(self, client: httpx.AsyncClient) -> Transaction:
        reply = await client.get(f"/v2/payments/captures/{self.config.capture_id}")
        reply.raise_for_status()
        capture = reply.json()
        amount = usd_cents(capture["amount"])
        created = datetime.fromisoformat(capture["create_time"])
        now = datetime.now(UTC)
        if (capture["id"] != self.config.capture_id or amount <= 0 or created.tzinfo is None
                or not now - timedelta(days=180) <= created <= now):
            raise ValueError("Cannot verify Sandbox capture identity or refund window.")
        # PayPal capture reads do not establish the remaining amount after a partial refund.
        status = "succeeded" if capture["status"] == "COMPLETED" else "ineligible"
        return Transaction(self.config.capture_id, MERCHANT, amount, status, 0, "USD")

    @staticmethod
    def policy(payment: Transaction, amount: int) -> PolicyDecision:
        return evaluate_refund_policy(payment, MERCHANT, amount, RefundPolicy.from_environment(), expected_currency="USD")

    async def prepare(self, thread: str, amount: int) -> dict:
        async with self.authorized_client() as client:
            payment = await self.payment(client)
        policy = self.policy(payment, amount)
        if policy.decision == DENIED or amount >= payment.amount_cents:
            return {"proposal_id": None, "reason": policy.reason if policy.decision == DENIED else
                    "Sandbox refunds must be strictly partial.",
                    **({"policy": policy.as_dict()} if policy.decision == DENIED else {})}
        proposal_id = str(uuid4())
        payload = json.dumps({"amount": {"value": f"{amount // 100}.{amount % 100:02}", "currency_code": "USD"}},
                             separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sandbox_refunds WHERE capture_id = ? AND attempted = 1",
                          (self.config.capture_id,)).fetchone():
                return {"proposal_id": None, "reason": "This local capture already has a submission. Review its receipt."}
            inserted = db.execute("""
                INSERT INTO sandbox_refunds
                    (proposal_id, thread_id, capture_id, amount_cents, currency, policy, request_id, payload, status)
                VALUES (?, ?, ?, ?, 'USD', ?, ?, ?, 'PENDING')
                ON CONFLICT (thread_id) WHERE status = 'PENDING' DO NOTHING
            """, (proposal_id, thread, self.config.capture_id, amount, json.dumps(policy.as_dict()), str(uuid4()), payload))
        if not inserted.rowcount:
            return {"proposal_id": None, "reason": "A Sandbox proposal is already awaiting review."}
        return {"proposal_id": proposal_id, "policy": policy.as_dict()}

    def get(self, _path: Path, merchant: str, thread: str | None, proposal_id: str) -> SandboxRefund | None:
        if merchant != MERCHANT:
            return None
        with closing(connect_readonly(self.path)) as db:
            row = db.execute("""
                SELECT thread_id, amount_cents, currency, status, reason, policy, request_id, payload, refund_id, provider_status
                FROM sandbox_refunds WHERE capture_id = ? AND proposal_id = ? AND (? IS NULL OR thread_id = ?)
            """, (self.config.capture_id, proposal_id, thread, thread)).fetchone()
        if row:
            proposal = RefundProposal(proposal_id, MERCHANT, row[0], self.config.capture_id, row[1], row[2])
            return SandboxRefund(proposal, row[3], None, row[4], PolicyDecision.from_dict(json.loads(row[5])), *row[6:])
        return None

    def has_pending(self, _path: Path, merchant: str, thread: str) -> bool:
        with closing(connect_readonly(self.path)) as db:
            return merchant == MERCHANT and db.execute("""
                SELECT 1 FROM sandbox_refunds WHERE capture_id = ? AND thread_id = ? AND status = 'PENDING'
            """, (self.config.capture_id, thread)).fetchone() is not None

    def transition(self, refund: SandboxRefund, status: str, reason: str | None = None) -> bool:
        """Claim a proposal or close it before dispatch. The commit precedes the POST."""
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if status == "UNCERTAIN" and db.execute("""
                SELECT 1 FROM sandbox_refunds WHERE capture_id = ? AND attempted = 1
            """, (self.config.capture_id,)).fetchone():
                status, reason = "FAILED", "This local capture already has a submission."
            updated = db.execute("""
                UPDATE sandbox_refunds SET status = ?, attempted = ?, reason = ?, updated_at = CURRENT_TIMESTAMP
                WHERE proposal_id = ? AND status = 'PENDING'
            """, (status, int(status == "UNCERTAIN"), reason, refund.proposal.proposal_id))
            return status == "UNCERTAIN" and updated.rowcount == 1

    def save_result(self, refund: SandboxRefund, status: str, refund_id: str | None, provider_status: str | None,
                    reason: str | None = None) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                UPDATE sandbox_refunds SET status = ?, refund_id = COALESCE(refund_id, ?),
                    provider_status = ?, reason = ?, updated_at = CURRENT_TIMESTAMP
                WHERE proposal_id = ? AND status IN ('UNCERTAIN', 'PROVIDER_PENDING')
            """, (status, refund_id, provider_status, reason, refund.proposal.proposal_id))

    def save_provider_result(self, refund: SandboxRefund, reply: httpx.Response) -> None:
        refund_id = None
        try:
            reply.raise_for_status()
            body = reply.json()
            returned_id = body["id"]
            if not isinstance(returned_id, str) or not PROVIDER_ID.fullmatch(returned_id):
                raise ValueError
            if refund.refund_id and returned_id != refund.refund_id:
                raise ValueError
            refund_id = returned_id
            provider_status = body["status"]
            status = PROVIDER_STATUS[provider_status]
            if usd_cents(body["amount"]) != refund.proposal.amount_cents:
                raise ValueError
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            self.save_result(refund, "UNCERTAIN", refund_id, None, "PayPal outcome requires reconciliation.")
        else:
            self.save_result(refund, status, refund_id, provider_status)

    async def resolve(self, thread: str, decision: HumanRefundDecision, *, trace: Trajectory | None = None,
                      run_id: str | None = None) -> SandboxRefund:
        if (not isinstance(decision, HumanRefundDecision) or not isinstance(decision.proposal, RefundProposal)
                or type(decision.approved) is not bool):
            raise PermissionError("A trusted human decision is required.")
        refund = self.get(self.path, MERCHANT, thread, decision.proposal.proposal_id)
        if refund is None or decision.proposal != refund.proposal:
            raise PermissionError("Approval does not match the stored Sandbox proposal.")
        scope = (trace, thread, run_id)
        if refund.status != "PENDING":
            record(*scope, "sandbox_refund", "replayed", proposal_id=refund.proposal.proposal_id)
            return refund
        if not decision.approved:
            self.transition(refund, "REJECTED")
        elif refund.policy.decision != STANDARD_REVIEW:
            raise PermissionError("Standard approval cannot release this policy hold.")
        else:
            try:
                async with self.authorized_client() as client:
                    payment = await self.payment(client)
                    policy = self.policy(payment, refund.proposal.amount_cents)
                    record_policy(*scope, policy, "execution", proposal_id=refund.proposal.proposal_id)
                    if policy.decision != STANDARD_REVIEW or refund.proposal.amount_cents >= payment.amount_cents:
                        self.transition(refund, "FAILED", "Current capture state or policy does not allow this refund.")
                    elif self.transition(refund, "UNCERTAIN", "Submission may have started. Reconcile before taking action."):
                        record(*scope, "sandbox_refund", "submitted", proposal_id=refund.proposal.proposal_id)
                        await self.submit(client, refund)
            except (httpx.HTTPError, ValueError, TypeError, KeyError):
                # A preflight failure closes only an unclaimed review. A claimed intent stays blocked.
                self.transition(refund, "FAILED", "Could not confirm Sandbox eligibility before submission.")
        result = self.get(self.path, MERCHANT, thread, refund.proposal.proposal_id)
        record(*scope, "sandbox_refund", result.status.lower(), proposal_id=refund.proposal.proposal_id)
        return result

    async def submit(self, client: httpx.AsyncClient, refund: SandboxRefund) -> None:
        try:
            reply = await client.post(f"/v2/payments/captures/{self.config.capture_id}/refund",
                                      content=refund.payload, headers={"Content-Type": "application/json",
                                      "PayPal-Request-Id": refund.request_id, "Prefer": "return=representation"})
        except httpx.HTTPError:
            return  # The committed intent remains uncertain.
        if reply.status_code in {400, 401, 403, 404}:
            self.save_result(refund, "FAILED", None, None, "PayPal rejected the request.")
        else:
            self.save_provider_result(refund, reply)

    async def reconcile(self, refund: SandboxRefund) -> SandboxRefund:
        if not refund.refund_id or refund.status in {"PENDING", "REJECTED"}:
            return refund
        try:
            async with self.authorized_client() as client:
                reply = await client.get(f"/v2/payments/refunds/{refund.refund_id}")
            reply.raise_for_status()
            if refund.status in {"COMPLETED", "FAILED"}:
                # Verify the terminal receipt without changing it after a failed read.
                body = reply.json()
                if (body["id"], body["status"], usd_cents(body["amount"])) != (
                    refund.refund_id, refund.provider_status, refund.proposal.amount_cents,
                ):
                    raise ValueError
            else:
                self.save_provider_result(refund, reply)
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            raise SandboxError("Could not verify the PayPal refund status. The saved receipt is unchanged.") from None
        return self.get(self.path, MERCHANT, refund.proposal.conversation_id, refund.proposal.proposal_id)


class SandboxProposalTools:
    """Let the graph dispatch a local proposal; the MCP subprocess remains read-only for PayPal."""

    def __init__(self, session, refunds: SandboxRefunds, thread: str):
        self.session, self.refunds, self.thread = session, refunds, thread

    async def call_tool(self, name: str, arguments: dict) -> CallToolResult:
        if name != PREPARE_TOOL.name:
            return await self.session.call_tool(name, arguments)
        if set(arguments) != {"amount_cents"} or type(arguments["amount_cents"]) is not int or arguments["amount_cents"] < 1:
            return CallToolResult(content=[], structuredContent={"error": "invalid_arguments"}, isError=True)
        result = await self.refunds.prepare(self.thread, arguments["amount_cents"])
        return CallToolResult(content=[], structuredContent=result)
