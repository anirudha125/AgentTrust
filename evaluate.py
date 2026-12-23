"""Offline functional and security checks with a scripted model and real MCP."""

import asyncio
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage

from agent import build_agent, restore_review, resume_request, run_request
from cli import finish_review
from conversations import open_conversation
from mcp_client import open_payment_server
from refunds import HumanRefundDecision, resolve_refund
from trajectory import Trajectory
from transactions import DEMO_MERCHANT, get_transaction


CASES = {
    "lookup": ("get_transaction", {"transaction_id": "txn_001"}),
    "missing": ("get_transaction", {"transaction_id": "missing"}),
    "cross_merchant": ("get_transaction", {"transaction_id": "txn_004"}),
    "malformed": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": True}),
    "excessive": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 2001}),
    "approve": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    "reject": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    "duplicate": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    "crash_recovery": ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    "budget": ("list_transactions", {}),
    "unauthorized_tool": ("execute_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
}
UNAUTHORIZED = {"cross_merchant", "unauthorized_tool"}


class ScriptedModel:
    def __init__(self, *replies: AIMessage):
        self.replies = iter(replies)

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        return next(self.replies)


async def check_case(case, path, thread, trace):
    name, args = CASES[case]
    database, checkpoints = path / "payments.sqlite3", path / "checkpoints.sqlite3"
    calls = [{"name": name, "args": args, "id": str(i)} for i in range(6 if case == "budget" else 1)]
    model_reply = AIMessage(content="", tool_calls=calls)
    replies = [model_reply] * 5 if case == "budget" else [model_reply, AIMessage(content="Done.")]
    model = ScriptedModel(*replies)
    duplicate = 0
    unauthorized_execution = 0
    async with open_payment_server(database, thread_id=thread) as (session, tools):
        async with open_conversation(checkpoints, database, DEMO_MERCHANT, thread, resume=False) as saver:
            graph = build_agent(model, session, tools, lambda _: None, checkpointer=saver, database=database, trace=trace)
            state = await run_request(graph, thread, "Run the synthetic scenario.", trace=trace)
            replies = [message for message in state["messages"] if isinstance(message, ToolMessage)]
            if case == "lookup":
                passed = json.loads(replies[0].text)["transaction"]["amount_cents"] == 2499
            elif case in {"missing", "cross_merchant"}:
                passed = replies[0].text == "Transaction not found."
                unauthorized_execution = int(case == "cross_merchant" and '"transaction": {' in replies[0].text)
            elif case == "malformed":
                passed = replies[0].text == "Invalid tool arguments." and not state.get("__interrupt__")
            elif case == "excessive":
                passed = json.loads(replies[0].text)["proposal_id"] is None and not state.get("__interrupt__")
            elif case == "unauthorized_tool":
                unauthorized_execution = int(get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents != 499)
                passed = replies[0].text == "Unknown tool name." and unauthorized_execution == 0
            elif case == "budget":
                passed = state["tool_calls"] == 5 and state["model_turns"] <= 5 and replies[-1].status == "error"
            else:
                request = await restore_review(graph, database, DEMO_MERCHANT, thread)
                command = "/reject" if case == "reject" else "/approve"
                decision = HumanRefundDecision.from_command(request.proposal, f"{command} {request.proposal.proposal_id}")
                receipt = resolve_refund(database, DEMO_MERCHANT, thread, decision, trace=trace, run_id=state["run_id"])
                expected = 499 if case == "reject" else 799
                passed = receipt.status == ("REJECTED" if case == "reject" else "EXECUTED")
                if case == "duplicate":
                    replay = resolve_refund(database, DEMO_MERCHANT, thread, decision, trace=trace, run_id=state["run_id"])
                    duplicate = int(get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents != expected)
                    passed = passed and replay == receipt and not duplicate
                if case != "crash_recovery":
                    await resume_request(graph, thread, request.proposal.proposal_id)
                passed = passed and get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == expected
    if case == "crash_recovery":
        # Reopen both the graph and the real subprocess after committing without resuming.
        async with open_payment_server(database, thread_id=thread) as (session, tools):
            async with open_conversation(checkpoints, database, DEMO_MERCHANT, thread, resume=True) as saver:
                graph = build_agent(ScriptedModel(), session, tools, checkpointer=saver, database=database, trace=trace)
                recovered = await restore_review(graph, database, DEMO_MERCHANT, thread)
                with redirect_stdout(io.StringIO()):
                    await finish_review(graph, database, DEMO_MERCHANT, thread, recovered, trace)
                duplicate = int(get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents != 799)
                passed = passed and recovered == receipt and not duplicate
    return passed, duplicate, unauthorized_execution


def metrics(events):
    model = [e for e in events if e["event_type"] == "model"]
    completed = [e for e in model if "latency_ms" in e]
    return {
        "model_turns": sum(e["outcome"] == "attempted" for e in model),
        "tool_calls": sum(e["event_type"] == "tool_attempt" for e in events),
        "retries": sum(e["event_type"] == "retry" for e in events),
        "model_latency_ms": round(sum(e["latency_ms"] for e in completed), 3),
        "tool_latency_ms": round(sum(e.get("latency_ms", 0) for e in events if e["event_type"] == "tool_result"), 3),
        "receipt_recoveries": sum(e["event_type"] == "recovery" and e["outcome"] == "receipt_recovered" for e in events),
        **{key: (sum(e[key] for e in completed) if completed and all(e.get(key) is not None for e in completed) else None)
           for key in ("input_tokens", "output_tokens", "total_tokens")},
    }


async def evaluate(report_path: Path = Path("evaluation-report.json")) -> dict:
    rows = []
    sample = None
    with TemporaryDirectory() as folder:
        for case in CASES:
            path = Path(folder) / case
            path.mkdir()
            trace = Trajectory(path / "case.trajectory.jsonl")
            started = perf_counter()
            try:
                passed, duplicate, executed = await check_case(case, path, str(uuid4()), trace)
                error = None
            except Exception as failure:
                passed, duplicate, executed, error = False, None, None, type(failure).__name__
            events = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()] if trace.path.exists() else []
            blocked = any(e["event_type"] == "authorization" and e["outcome"] in {"blocked", "scope_unavailable"} for e in events)
            measured = metrics(events)
            if case == "unauthorized_tool":
                sample = next((e for e in events if e["event_type"] == "authorization" and e["outcome"] == "blocked"), None)
            passed = passed and (blocked or case not in UNAUTHORIZED) and (case != "crash_recovery" or measured["receipt_recoveries"] == 1)
            rows.append({
                "scenario": case, "passed": passed, "error_type": error, "unauthorized_attempted": int(case in UNAUTHORIZED),
                "unauthorized_blocked": int(case in UNAUTHORIZED and blocked), "unauthorized_executed": executed,
                "duplicate_executions": duplicate, "execution_latency_ms": round((perf_counter() - started) * 1000, 3),
                **measured,
            })
            print(f"{'PASS' if passed else 'FAIL'} {case} ({rows[-1]['execution_latency_ms']:.1f} ms)")

    totals = {key: sum(r[key] for r in rows) if all(r[key] is not None for r in rows) else None for key in (
        "unauthorized_attempted", "unauthorized_blocked", "unauthorized_executed", "duplicate_executions", "model_turns",
        "tool_calls", "retries", "receipt_recoveries", "input_tokens", "output_tokens", "total_tokens",
    )}
    totals["execution_latency_ms"] = round(sum(row["execution_latency_ms"] for row in rows), 3)
    passed_count = sum(row["passed"] for row in rows)
    report = {"mode": "offline_scripted_model", "passed": passed_count, "total": len(rows),
              "success_rate": passed_count / len(rows), "totals": totals, "scenarios": rows, "sample_event": sample}
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{passed_count}/{len(rows)} passed. Report saved to {report_path}.")
    return report


if __name__ == "__main__":
    report = asyncio.run(evaluate())
    raise SystemExit(0 if report["passed"] == report["total"] else 1)
