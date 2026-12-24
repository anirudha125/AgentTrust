"""Streamlit's session-owned adapter to the shared AgentTrust workflow."""

import json
import os
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, ToolMessage

from agent import build_agent, restore_review, run_request
from cli import create_groq_model, finish_review
from conversations import ConversationError, open_conversation
from mcp_client import open_payment_server
from model_context import ContextLimits
from paypal_sandbox import SandboxConfig
from refunds import HumanRefundDecision, RefundProposal, RefundRequest, get_refund_request
from trajectory import Trajectory
from transactions import DEMO_MERCHANT, get_transaction, initialize_database, list_transactions


EXAMPLES = {
    "List my payments": ("list_transactions", {}),
    "Look up txn_001": ("get_transaction", {"transaction_id": "txn_001"}),
    "Prepare a 300-cent refund for txn_001": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    "Look up txn_004": ("get_transaction", {"transaction_id": "txn_004"}),
    "Check if 300 cents can be refunded on txn_001": (
        "check_refund_eligibility", {"transaction_id": "txn_001", "amount_cents": 300},
    ),
    "Prepare a 200-cent refund for txn_001": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 200}),
    "Prepare a 1,000-cent refund for txn_001": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 1000}),
}


class GuidedModel:
    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        latest = messages[-1]
        if isinstance(latest, ToolMessage):
            try:
                details = json.loads(latest.text)
            except ValueError:
                return AIMessage(content=latest.text)
            if "transactions" in details:
                count = len(details["transactions"])
                return AIMessage(content=f"Found {count} Juniper Books payments. See Transactions for the full list.")
            if details.get("eligible") is True:
                return AIMessage(content=f"Eligible. {details['remaining_refundable_cents']} cents remain refundable.")
            if "transaction" in details:
                payment = details["transaction"]
                return AIMessage(content=f"{payment['transaction_id']} · {payment['status']} · "
                                         f"{payment['amount_cents']} cents {payment['currency']}.")
            return AIMessage(content=details.get("reason", "The tool completed."))
        if latest.text.strip() not in EXAMPLES:
            return AIMessage(content="Choose an example query to run a guided demonstration.")
        tool, arguments = EXAMPLES[latest.text.strip()]
        return AIMessage(content="", tool_calls=[{"name": tool, "args": arguments, "id": str(uuid4())}])


def web_configuration(mode: str, *, sandbox_reads: bool = True):
    if mode == "guided":
        return GuidedModel(), "", None
    if mode != "live":
        raise ConversationError("Set AGENTTRUST_MODE to guided or live in the server environment.")
    load_dotenv(Path(__file__).with_name(".env"))
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        raise ConversationError("Set GROQ_API_KEY on the server to use local live mode.")
    sandbox = (SandboxConfig.from_environment()
               if sandbox_reads and os.getenv("AGENTTRUST_ENABLE_PAYPAL_SANDBOX") == "1" else None)
    return create_groq_model(key), key, sandbox


class WebSession:
    def __init__(self, *, sandbox_reads: bool = True):
        self.folder = TemporaryDirectory(prefix="agenttrust-web-")
        path = Path(self.folder.name)
        self.database = path / "payments.sqlite3"
        self.checkpoints = path / "checkpoints.sqlite3"
        self.trace = Trajectory(path / "session.trajectory.jsonl")
        self.thread_id = str(uuid4())
        self.registered = False
        self.state: dict = {}
        self.receipt_id: str | None = None
        self.sandbox_reads = sandbox_reads
        initialize_database(self.database)

    def close(self) -> None:
        self.folder.cleanup()

    def request(self, proposal_id: str) -> RefundRequest | None:
        return get_refund_request(self.database, DEMO_MERCHANT, self.thread_id, proposal_id)

    def payments(self):
        return list_transactions(self.database, DEMO_MERCHANT)

    def payment(self, transaction_id: str):
        return get_transaction(self.database, DEMO_MERCHANT, transaction_id)

    def events(self) -> list[dict]:
        if not self.trace.path.exists():
            return []
        return [json.loads(line) for line in self.trace.path.read_text(encoding="utf-8").splitlines()]

    def pending(self) -> RefundProposal | None:
        proposal = self.state.get("proposal")
        request = self.request(proposal["proposal_id"]) if proposal else None
        return request.proposal if request and request.status == "PENDING" else None

    def save_receipt(self, request: RefundRequest) -> None:
        self.receipt_id = request.proposal.proposal_id

    async def act(
        self, mode: str, *, prompt: str | None = None, decision: HumanRefundDecision | None = None,
        public_model=None, public_key: str = "", model_error_message=None,
        context_limits: ContextLimits | None = None,
        public_input_room: Callable[[], int] | None = None,
    ) -> None:
        if public_model is not None:
            model, api_key, sandbox = public_model, public_key, None
        else:
            model, api_key, sandbox = web_configuration(mode, sandbox_reads=self.sandbox_reads)
        async with open_payment_server(self.database, thread_id=self.thread_id, sandbox=sandbox) as (session, tools):
            async with open_conversation(
                self.checkpoints, self.database, DEMO_MERCHANT, self.thread_id, resume=self.registered,
            ) as saver:
                self.registered = True
                graph = build_agent(model, session, tools, lambda _: None, checkpointer=saver,
                                    database=self.database, api_key=api_key, trace=self.trace,
                                    model_error_message=model_error_message, context_limits=context_limits,
                                    public_input_room=public_input_room)
                review = await restore_review(graph, self.database, DEMO_MERCHANT, self.thread_id)
                self.state = (await graph.aget_state({"configurable": {"thread_id": self.thread_id}})).values
                if review and (review.status != "PENDING" or (decision and decision.proposal == review.proposal)):
                    self.state = await finish_review(
                        graph, self.database, DEMO_MERCHANT, self.thread_id, review, self.trace,
                        decision=decision, emit=lambda _: None, on_receipt=self.save_receipt,
                    )
                elif review is None and prompt and decision is None:
                    self.state = await run_request(graph, self.thread_id, prompt, api_key=api_key, trace=self.trace)
                    await restore_review(graph, self.database, DEMO_MERCHANT, self.thread_id)
