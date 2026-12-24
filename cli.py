"""Interactive entry point for one AgentTrust conversation."""

import argparse
import asyncio
import math
import os
import signal
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, time
from uuid import uuid4

from dotenv import load_dotenv
from langchain_groq import ChatGroq
from langgraph.graph.state import CompiledStateGraph

from agent import build_agent, restore_review, resume_request, run_request
from conversations import ConversationError, open_conversation, validate_conversation_id, validate_database_paths
from mcp_client import open_payment_server
from paypal_sandbox import SANDBOX_TOOL, SandboxConfig
from refund_policy import STANDARD_REVIEW, PolicyDecision
from refunds import HumanRefundDecision, RefundProposal, RefundRequest, refund_receipt, resolve_refund
from transactions import DEFAULT_DATABASE, DEMO_MERCHANT
from trajectory import Trajectory, record


DEFAULT_MODEL = "openai/gpt-oss-20b"


def create_groq_model(api_key: str, timeout: float = 30, *, public_client=None, output_tokens: int = 512):
    model_name = DEFAULT_MODEL if public_client else os.getenv("GROQ_MODEL", "").strip() or DEFAULT_MODEL
    options = {"include_reasoning": False} if model_name.startswith("openai/gpt-oss-") else {}
    public = {}
    if public_client:
        options.update(max_completion_tokens=output_tokens)
        public = {"http_async_client": public_client, "base_url": "https://api.groq.com",
                  "reasoning_effort": "low"}
    return ChatGroq(model=model_name, api_key=api_key, max_retries=0, timeout=timeout + 1, model_kwargs=options, **public)


def read_prompt(label: str) -> str:
    # The terminal read blocks while the MCP connection is idle. Handle Ctrl+C immediately.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return input(label).strip()
    finally:
        signal.signal(signal.SIGINT, previous)


def read_refund_decision(
    proposal: RefundProposal, scope: tuple = (None, "", None), policy: PolicyDecision | None = None,
) -> HumanRefundDecision | None:
    print(f"[review] {proposal.merchant} | {proposal.transaction_id} | {proposal.amount_cents} cents "
          f"{proposal.currency} | proposal {proposal.proposal_id}")
    held = policy is not None and policy.decision != STANDARD_REVIEW
    if policy:
        print(f"[policy] {policy.decision} | {policy.as_dict()['policy_version']} | {policy.reason}")
    if held:
        print(f"Additional review is required. Enter /reject {proposal.proposal_id} to close the hold, or /exit.")
    else:
        print(f"Enter /approve {proposal.proposal_id} or /reject {proposal.proposal_id}.")
    while True:
        try:
            text = read_prompt("Review> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if text.lower() == "/exit":
            return None
        decision = HumanRefundDecision.from_command(proposal, text)
        if decision is not None and (not held or not decision.approved):
            return decision
        record(*scope, "human_decision", "blocked", proposal_id=proposal.proposal_id)
        if held:
            print("The proposal is held for additional review. Enter the rejection command or /exit.")
        else:
            print("Enter the exact approval or rejection command shown above, or /exit.")


async def finish_review(
    agent: CompiledStateGraph, database: Path, merchant: str, thread_id: str, request: RefundRequest,
    trace: Trajectory | None = None,
    *, decision: HumanRefundDecision | None = None, emit: Callable[[str], None] | None = None,
    on_receipt: Callable[[RefundRequest], None] | None = None,
    sandbox_resolve=None, format_receipt=refund_receipt,
) -> dict | None:
    state = (await agent.aget_state({"configurable": {"thread_id": thread_id}})).values
    scope = (trace, thread_id, state.get("run_id"))
    emit = emit or (lambda text: print(text, flush=True))
    if request.status == "PENDING":
        if decision and decision.proposal != request.proposal:
            raise ConversationError("The decision does not match the active refund review.")
        decision = decision or read_refund_decision(request.proposal, scope, request.policy)
        if decision is None:
            record(*scope, "human_decision", "deferred", proposal_id=request.proposal.proposal_id)
            print("[review] Proposal still pending. Use --resume with this conversation ID to return.")
            return None
        elapsed = {"wait_ms": max(0, time() - state["review_since"]) * 1000} if state.get("review_since") else {}
        record(*scope, "human_decision", "approved" if decision.approved else "rejected",
               proposal_id=request.proposal.proposal_id, **elapsed)
        started = perf_counter()
        try:
            if sandbox_resolve is None:
                request = resolve_refund(database, merchant, thread_id, decision, trace=trace, run_id=scope[2])
            else:
                request = await sandbox_resolve(thread_id, decision, trace=trace, run_id=scope[2])
        except Exception:
            record(*scope, "active", "failed", latency_ms=(perf_counter() - started) * 1000)
            raise ConversationError("Could not verify or save the refund decision. Resume the conversation to check its status.") from None
        record(*scope, "active", "completed", latency_ms=(perf_counter() - started) * 1000)
    else:
        record(*scope, "recovery", "receipt_recovered", proposal_id=request.proposal.proposal_id, refund_status=request.status)
        emit("[recovery] Found the existing refund receipt.")
    if on_receipt:
        on_receipt(request)
    emit(f"[refund] {format_receipt(request)}")
    started = perf_counter()
    try:
        result = await resume_request(agent, thread_id, request.proposal.proposal_id)
    except Exception:
        record(*scope, "recovery", "failed", latency_ms=(perf_counter() - started) * 1000)
        raise ConversationError("The refund result is saved. Use --resume to reconcile the conversation.") from None
    record(*scope, "recovery", "resumed", latency_ms=(perf_counter() - started) * 1000)
    record(*scope, "run", "completed", model_turns=result.get("model_turns"), tool_calls=result.get("tool_calls"))
    return result


async def conversation_loop(
    agent: CompiledStateGraph, database: Path, merchant: str, thread_id: str, api_key: str,
    trace: Trajectory | None = None,
    *, restore=restore_review, finish=finish_review,
) -> None:
    print(f"Conversation ID: {thread_id}", flush=True)
    print("AgentTrust payment demo. Type /exit to quit.")
    started = perf_counter()
    saved = (await agent.aget_state({"configurable": {"thread_id": thread_id}})).values
    scope = (trace, thread_id, saved.get("run_id"))
    try:
        restored = await restore(agent, database, merchant, thread_id)
    except ConversationError:
        record(*scope, "recovery", "blocked", latency_ms=(perf_counter() - started) * 1000)
        raise
    record(*scope, "recovery", "approval_restored" if restored else "history_restored",
           latency_ms=(perf_counter() - started) * 1000)
    if restored and await finish(agent, database, merchant, thread_id, restored, trace) is None:
        return

    while True:
        try:
            prompt = read_prompt("You> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if prompt.lower() == "/exit":
            break
        if not prompt:
            continue
        if prompt.split()[0].lower() in {"/approve", "/reject"}:
            record(trace, thread_id, str(uuid4()), "authorization", "blocked")
            print("Approval commands are accepted at an active Review prompt.")
            continue
        result = await run_request(agent, thread_id, prompt, api_key=api_key, trace=trace)
        started = perf_counter()
        try:
            review = await restore(agent, database, merchant, thread_id)
        except ConversationError:
            record(trace, thread_id, result["run_id"], "recovery", "blocked", latency_ms=(perf_counter() - started) * 1000)
            raise
        record(trace, thread_id, result["run_id"], "active", "completed", latency_ms=(perf_counter() - started) * 1000)
        if review:
            result = await finish(agent, database, merchant, thread_id, review, trace)
            if result is None:
                break
        print(f"[done] {result['model_turns']} model turn(s), {result['tool_calls']} tool call(s)")
        if not review:
            # Prefix each line so model text cannot masquerade as a trusted receipt.
            for line in result["messages"][-1].text.splitlines():
                print("Agent> " + "".join(char for char in line if char.isprintable()))


async def chat(
    database: Path = DEFAULT_DATABASE, *, checkpoints: Path | None = None, resume: str | None = None,
    llm_timeout: float = 30, mcp_timeout: float = 15,
) -> int:
    checkpoints = checkpoints or database.with_name(f"{database.stem}.checkpoints.sqlite3")
    trace_path = database.with_name(f"{database.name}.trajectory.jsonl")
    trace = Trajectory(trace_path)
    try:
        validate_database_paths(database, checkpoints)
        thread_id = validate_conversation_id(resume) if resume is not None else str(uuid4())
        if resume is not None and (not database.is_file() or not checkpoints.is_file()):
            raise ConversationError("Resume requires the original payment and checkpoint files.")
    except ConversationError as error:
        print(error)
        return 1
    for protected in (database, checkpoints, Path(__file__).with_name(".env")):
        try:
            validate_database_paths(protected, trace_path)
        except (ConversationError, OSError):
            trace = None
            break

    load_dotenv(Path(__file__).with_name(".env"))
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        print("Set GROQ_API_KEY in .env or the environment before starting AgentTrust.")
        return 1

    try:
        model = create_groq_model(api_key, llm_timeout)
    except Exception:
        print("Could not initialize the Groq client. Check the local configuration.")
        return 1

    sandbox = SandboxConfig.from_environment() if os.getenv("AGENTTRUST_ENABLE_PAYPAL_SANDBOX") == "1" else None
    merchant = DEMO_MERCHANT
    try:
        async with open_payment_server(database, merchant, thread_id=thread_id, timeout=mcp_timeout, sandbox=sandbox) as (session, tools):
            try:
                async with open_conversation(checkpoints, database, merchant, thread_id, resume=resume is not None) as saver:
                    agent = build_agent(
                        model, session, tools, checkpointer=saver, database=database, merchant=merchant,
                        llm_timeout=llm_timeout, mcp_timeout=mcp_timeout, api_key=api_key,
                        trace=trace,
                    )
                    await conversation_loop(agent, database, merchant, thread_id, api_key, trace)
            except ConversationError as error:
                print(error)
                return 1
            except Exception:
                print("Could not save or read the conversation. Use --resume to check the saved state.")
                return 1
    except Exception:
        print("Could not start or maintain the MCP payment server. Check the database path or MCP timeout.")
        return 1
    print("Goodbye.")
    return 0


def timeout_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Timeout must be a positive number of seconds.")
    return seconds


async def verify_paypal_sandbox() -> int:
    load_dotenv(Path(__file__).with_name(".env"))
    sandbox = SandboxConfig.from_environment()
    if sandbox is None:
        print("Set the PayPal Sandbox client ID, secret, and capture ID before verifying.")
        return 1
    try:
        with TemporaryDirectory() as folder:
            async with open_payment_server(Path(folder) / "payments.sqlite3", sandbox=sandbox) as (session, tools):
                if SANDBOX_TOOL in tools:
                    reply = await session.call_tool(SANDBOX_TOOL, {})
                    if not reply.isError and reply.structuredContent:
                        capture = reply.structuredContent
                        print(f"Sandbox capture: {capture['status']} · {capture['amount']} {capture['currency']}")
                        return 0
    except Exception:
        pass
    print("Could not read the configured PayPal Sandbox capture.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="AgentTrust synthetic payment demo")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE, help="Path to the synthetic SQLite database")
    parser.add_argument("--checkpoints", type=Path, help="Path to the separate conversation database")
    parser.add_argument("--resume", metavar="CONVERSATION_ID", help="Resume a conversation using its printed UUID")
    parser.add_argument("--llm-timeout", type=timeout_seconds, default=30, help="Model deadline in seconds (default: 30)")
    parser.add_argument("--mcp-timeout", type=timeout_seconds, default=15, help="MCP deadline in seconds (default: 15)")
    parser.add_argument("--verify-paypal-sandbox", action="store_true", help="Read the configured Sandbox capture without Groq")
    parser.add_argument("--sandbox-refund", action="store_true", help="Open the private PayPal Sandbox refund CLI")
    parser.add_argument("--sandbox-reconcile", metavar="PROPOSAL_ID", help="Read a stored Sandbox refund status without submitting")
    args = parser.parse_args()
    try:
        if args.sandbox_refund or args.sandbox_reconcile:
            if not args.sandbox_refund or args.verify_paypal_sandbox or args.checkpoints or args.database != DEFAULT_DATABASE:
                parser.error("Sandbox refund mode uses its own database and checkpoint files.")
            if args.sandbox_reconcile and args.resume:
                parser.error("Choose either Sandbox status reconciliation or conversation resume.")
            try:
                from sandbox_cli import run_sandbox_cli
            except ModuleNotFoundError as error:
                if error.name != "sandbox_cli":
                    raise
                print("The private Sandbox refund CLI is unavailable in this distribution.")
                return 1
            return asyncio.run(run_sandbox_cli(
                resume=args.resume, reconcile=args.sandbox_reconcile, llm_timeout=args.llm_timeout,
                mcp_timeout=args.mcp_timeout,
            ))
        if args.verify_paypal_sandbox:
            return asyncio.run(verify_paypal_sandbox())
        return asyncio.run(chat(
            args.database, checkpoints=args.checkpoints, resume=args.resume,
            llm_timeout=args.llm_timeout, mcp_timeout=args.mcp_timeout,
        ))
    except KeyboardInterrupt:
        print("\nGoodbye.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
