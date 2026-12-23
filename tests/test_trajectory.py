import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from mcp.types import CallToolResult, Tool

from agent import build_agent, run_request
from refunds import resolve_refund
from test_agent import ScriptedModel, tool_call
from trajectory import Trajectory
from transactions import DEMO_MERCHANT, get_transaction, initialize_database


def test_schema_allowlists_and_distinct_event_ids(tmp_path):
    trace = Trajectory(tmp_path / "events.jsonl")
    thread, run = str(uuid4()), str(uuid4())
    trace.record(thread, run, "tool_request", "attempted", tool="gsk_secret", prompt="raw secret", latency_ms=float("nan"))
    trace.record(thread, run, "model", "completed", input_tokens=None, output_tokens=0, latency_ms=1.5)
    trace.record("secret", run, "tool_request", "attempted")
    rows = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 and rows[0]["event_id"] != rows[1]["event_id"]
    assert set(rows[0]) == {"schema_version", "event_id", "timestamp", "conversation_id", "run_id", "event_type", "outcome"}
    assert UUID(rows[0]["event_id"]).version == 4 and datetime.fromisoformat(rows[0]["timestamp"]).utcoffset().total_seconds() == 0
    assert rows[1]["input_tokens"] is None and rows[1]["output_tokens"] == 0


def test_model_usage_retry_and_budget_metrics(tmp_path):
    trace = Trajectory(tmp_path / "events.jsonl")
    session = AsyncMock()
    session.call_tool.side_effect = [TimeoutError(), CallToolResult(content=[], structuredContent={"transactions": []})]
    model = ScriptedModel(
        AIMessage(content="", tool_calls=[tool_call("list_transactions", {})],
                  usage_metadata={"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}),
        AIMessage(content="response secret", additional_kwargs={"reasoning_content": "private reasoning"},
                  response_metadata={"token_usage": {"prompt_tokens": 8}},
                  usage_metadata={"input_tokens": 8, "output_tokens": 0, "total_tokens": 8}),
    )
    from mcp_client import PERMITTED_TOOLS

    tools = {name: Tool(name=name, inputSchema={"type": "object"}) for name in PERMITTED_TOOLS}
    graph = build_agent(model, session, tools, checkpointer=InMemorySaver(), trace=trace)
    thread = str(uuid4())
    result = asyncio.run(run_request(graph, thread, "prompt secret", trace=trace))
    raw = trace.path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in raw.splitlines()]
    assert "secret" not in raw and "private reasoning" not in raw
    assert {e["run_id"] for e in events} == {result["run_id"]}
    assert {e["conversation_id"] for e in events} == {thread}
    usage = [e for e in events if e["event_type"] == "model" and e["outcome"] == "completed"]
    assert [tuple(e[k] for k in ("input_tokens", "output_tokens", "total_tokens")) for e in usage] == [(4, 2, 6), (8, None, None)]
    assert all(e["latency_ms"] >= 0 for e in usage)
    assert sum(e["event_type"] == "retry" for e in events) == 1
    assert sum(e["event_type"] == "tool_attempt" for e in events) == result["tool_calls"] == 2


def test_failed_log_write_does_not_authorize_refund(tmp_path):
    payment = tmp_path / "payments.sqlite3"
    initialize_database(payment)
    with pytest.raises(PermissionError):
        resolve_refund(payment, DEMO_MERCHANT, str(uuid4()), {"approved": True},
                       trace=Trajectory(tmp_path), run_id=str(uuid4()))
    assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 499
