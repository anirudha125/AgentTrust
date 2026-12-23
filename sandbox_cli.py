"""Local terminal entry point. This module is excluded from the guided image."""

import os
import sys
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import load_dotenv

from agent import build_agent, restore_review
from cli import conversation_loop, create_groq_model, finish_review
from conversations import ConversationError, open_conversation, validate_conversation_id
from mcp_client import open_payment_server
from paypal_sandbox import SANDBOX_TOOL, SandboxConfig, SandboxError
from sandbox_refunds import MERCHANT, PREPARE_TOOL, SandboxProposalTools, SandboxRefunds, display_refund
from trajectory import Trajectory, record


ROOT = Path(__file__).resolve().parent
LEDGER = ROOT / "agenttrust.sandbox.sqlite3"
CHECKPOINTS = ROOT / "agenttrust.sandbox.checkpoints.sqlite3"
TRACE = ROOT / "agenttrust.sandbox.trajectory.jsonl"


async def run_sandbox_cli(*, resume: str | None, reconcile: str | None, llm_timeout: float, mcp_timeout: float) -> int:
    load_dotenv(ROOT / ".env")
    if os.getenv("AGENTTRUST_ENABLE_SANDBOX_REFUNDS") != "1" or os.getenv("AGENTTRUST_MODE") == "guided":
        print("Enable AGENTTRUST_ENABLE_SANDBOX_REFUNDS=1 in the private local CLI environment.")
        return 1
    if reconcile is None and not sys.stdin.isatty():
        print("Sandbox refunds require an interactive local terminal.")
        return 1
    config = SandboxConfig.from_environment()
    if config is None:
        print("Configure the Sandbox credentials and capture ID before opening this workflow.")
        return 1
    try:
        if (resume or reconcile) and not LEDGER.is_file():
            raise ConversationError("The original Sandbox ledger is required.")
        refunds = SandboxRefunds(LEDGER, config)
        if reconcile:
            request = refunds.get(LEDGER, MERCHANT, None, validate_conversation_id(reconcile))
            if request is None:
                raise ConversationError("No matching proposal in the configured Sandbox capture ledger.")
            result = await refunds.reconcile(request)
            if result.refund_id:
                record(Trajectory(TRACE), result.proposal.conversation_id, str(uuid4()), "sandbox_refund", "reconciled",
                       proposal_id=result.proposal.proposal_id)
            print(f"[refund] {display_refund(result)}")
            if result.refund_id:
                print("Read-only reconciliation finished. No refund request was sent.")
            elif result.status == "UNCERTAIN":
                print("No refund ID is known. Inspect PayPal Sandbox activity. The ledger still blocks resubmission.")
            return 0

        thread = validate_conversation_id(resume) if resume else str(uuid4())
        key = os.getenv("GROQ_API_KEY", "").strip()
        if not key:
            raise ConversationError("Configure GROQ_API_KEY to use the private Sandbox agent.")
        trace = Trajectory(TRACE)
        # MCP needs its ordinary store for initialization. Use temporary storage for its unused synthetic tools.
        with TemporaryDirectory(prefix="agenttrust-sandbox-mcp-") as directory:
            async with open_payment_server(Path(directory) / "payments.sqlite3", thread_id=thread,
                                           timeout=mcp_timeout, sandbox=config) as (session, advertised):
                tools = {SANDBOX_TOOL: advertised[SANDBOX_TOOL], PREPARE_TOOL.name: PREPARE_TOOL}
                async with open_conversation(CHECKPOINTS, LEDGER, f"{MERCHANT}:{config.capture_id}", thread,
                                             resume=resume is not None) as saver:
                    graph = build_agent(
                        create_groq_model(key, llm_timeout), SandboxProposalTools(session, refunds, thread), tools,
                        checkpointer=saver, database=LEDGER, merchant=MERCHANT, api_key=key, trace=trace,
                        llm_timeout=llm_timeout, mcp_timeout=mcp_timeout, proposal_tool=PREPARE_TOOL.name,
                        proposal_transaction=config.capture_id, refund_lookup=refunds.get,
                        format_receipt=lambda request: f"PayPal Sandbox refund outcome: {request.status}.",
                    )
                    await conversation_loop(
                        graph, LEDGER, MERCHANT, thread, key, trace,
                        restore=partial(restore_review, refund_lookup=refunds.get, pending_lookup=refunds.has_pending),
                        finish=partial(finish_review, sandbox_resolve=refunds.resolve, format_receipt=display_refund),
                    )
        return 0
    except (ConversationError, SandboxError) as error:
        print(error)
        return 1
    except Exception:
        print("Could not complete the private Sandbox workflow. Inspect the saved ledger before proceeding.")
        return 1
