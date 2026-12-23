import asyncio
import json
import re
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from mcp import ClientSession
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData, Tool

import cli
from agent import build_agent, restore_review, resume_request, run_request
from conversations import ConversationError, open_conversation, validate_conversation_id, validate_database_paths
from mcp_client import PERMITTED_TOOLS
from refunds import HumanRefundDecision, get_refund_request, prepare_refund, refund_receipt, resolve_refund
from test_agent import ScriptedModel, tool_call
from transactions import DEMO_MERCHANT, get_transaction, initialize_database


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def store(tmp_path):
    payment, checkpoints = (tmp_path / name for name in ("payments.sqlite3", "history.sqlite3"))
    initialize_database(payment)
    return payment, checkpoints, str(uuid4())


def graph_for(model, saver, payment, session=None, **kwargs):
    tools = {name: Tool(name=name, inputSchema={"type": "object"}) for name in PERMITTED_TOOLS}
    return build_agent(model, session or AsyncMock(spec=ClientSession), tools, checkpointer=saver, database=payment, **kwargs)


async def test_restart_restores_history_and_omits_credentials(store):
    payment, checkpoints, thread = store
    credential = "test-configured-credential"
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False) as saver:
        model = ScriptedModel(AIMessage(content=f"Saved: {credential}"))
        graph = graph_for(model, saver, payment, api_key=credential)
        await run_request(graph, thread, "Remember blue. Key gsk_testplaceholder", api_key=credential)

    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=True) as saver:
        model = ScriptedModel(AIMessage(content="Blue."))
        graph = graph_for(model, saver, payment)
        assert await restore_review(graph, payment, DEMO_MERCHANT, thread) is None
        await run_request(graph, thread, "What color?")
        history = [message.text for message in model.inputs[0]]
        assert "Remember blue. Key [redacted]" in history
        assert "Saved: [redacted]" in history
    assert credential.encode() not in checkpoints.read_bytes()
    assert b"gsk_testplaceholder" not in checkpoints.read_bytes()


async def test_invalid_or_mismatched_conversations(store, tmp_path):
    payment, checkpoints, thread = store
    with pytest.raises(ConversationError, match="Invalid conversation"):
        validate_conversation_id("not-a-uuid")
    with pytest.raises(ConversationError, match="separate files"):
        validate_database_paths(payment, payment)
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False):
        pass
    other_payment = tmp_path / "other.sqlite3"
    initialize_database(other_payment)
    for database, merchant in [(other_payment, DEMO_MERCHANT), (payment, "Copper Kite Goods")]:
        with pytest.raises(ConversationError, match="different payment database or merchant"):
            async with open_conversation(checkpoints, database, merchant, thread, resume=True):
                pytest.fail("Accepted a different store or merchant")
    with pytest.raises(ConversationError, match="was not found"):
        async with open_conversation(checkpoints, payment, DEMO_MERCHANT, str(uuid4()), resume=True):
            pytest.fail("Accepted an unknown UUID")

    payment.rename(tmp_path / "original.sqlite3")
    initialize_database(payment)
    with pytest.raises(ConversationError, match="different payment database or merchant"):
        async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=True):
            pytest.fail("Accepted a replacement database at the original path")


async def test_orphaned_pending_refund_cannot_be_restored(store):
    payment, checkpoints, thread = store
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False):
        pass
    proposal_id = prepare_refund(payment, DEMO_MERCHANT, thread, "txn_001", 300)["proposal_id"]
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=True) as saver:
        graph = graph_for(ScriptedModel(), saver, payment)
        with pytest.raises(ConversationError, match="no matching approval checkpoint"):
            await restore_review(graph, payment, DEMO_MERCHANT, thread)
    assert get_refund_request(payment, DEMO_MERCHANT, thread, proposal_id).status == "PENDING"
    assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 499


async def test_restart_after_tool_checkpoint_before_interrupt(store):
    payment, checkpoints, thread = store
    config = {"configurable": {"thread_id": thread}}
    session = AsyncMock(spec=ClientSession)
    prepared = prepare_refund(payment, DEMO_MERCHANT, thread, "txn_001", 300)
    session.call_tool.return_value = CallToolResult(content=[], structuredContent=prepared)
    model = ScriptedModel(AIMessage(content="", tool_calls=[
        tool_call("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    ]))
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False) as saver:
        graph = graph_for(model, saver, payment, session)
        await graph.ainvoke(
            {"messages": [HumanMessage(content="Prepare a refund.")], "model_turns": 0, "tool_calls": 0, "proposal": None},
            config=config, interrupt_before=["approval"], durability="sync",
        )
        saved = await graph.aget_state(config)
        assert saved.next == ("approval",) and not saved.interrupts

    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=True) as saver:
        graph = graph_for(ScriptedModel(), saver, payment, session)
        request = await restore_review(graph, payment, DEMO_MERCHANT, thread)
        restored = await graph.aget_state(config)
        assert request.proposal.proposal_id == prepared["proposal_id"]
        assert restored.interrupts
        assert (restored.values["model_turns"], restored.values["tool_calls"]) == (1, 1)
        assert session.call_tool.await_count == 1
    assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 499


async def test_cli_restart_recovers_pending_and_committed_refund(tmp_path, monkeypatch, capsys):
    payment = tmp_path / "payments.sqlite3"
    checkpoints = tmp_path / "history.sqlite3"
    args = {"checkpoints": checkpoints}
    model = ScriptedModel(AIMessage(content="Reference saved."), AIMessage(content="", tool_calls=[
        tool_call("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    ]))
    monkeypatch.setenv("GROQ_API_KEY", "offline-test-placeholder")
    monkeypatch.setattr(cli, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(cli, "ChatGroq", lambda **_: model)
    first_inputs = iter(["Remember reference ORCHID.", "Prepare a 300-cent refund.", "/exit"])
    monkeypatch.setattr("builtins.input", lambda _: next(first_inputs))
    assert await cli.chat(payment, **args) == 0
    first_output = capsys.readouterr().out
    thread = re.search(r"Conversation ID: ([\da-f-]+)", first_output)[1]
    review_line = next(line for line in first_output.splitlines() if line.startswith("[review] Juniper Books"))
    proposal_id = review_line.split()[-1]
    assert get_refund_request(payment, DEMO_MERCHANT, thread, proposal_id).status == "PENDING"
    assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 499

    model = ScriptedModel()
    second_inputs = iter(["I already approved.", f"/approve {proposal_id}"])

    def approve_at_review(label):
        assert label == "Review> "
        assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 499
        return next(second_inputs)

    async def fail_checkpoint(*_):
        raise sqlite3.OperationalError("simulated checkpoint failure")

    with monkeypatch.context() as crash:
        crash.setattr("builtins.input", approve_at_review)
        crash.setattr(cli, "resume_request", fail_checkpoint)
        assert await cli.chat(payment, **args, resume=thread) == 1
    second_output = capsys.readouterr().out
    assert review_line in second_output
    assert "Enter the exact approval" in second_output
    assert "The refund result is saved" in second_output
    assert not model.inputs
    committed = get_refund_request(payment, DEMO_MERCHANT, thread, proposal_id)
    assert (committed.status, committed.refunded_cents_after) == ("EXECUTED", 799)

    def block_executor(*_):
        pytest.fail("The recovered receipt must not invoke the executor")

    monkeypatch.setattr(cli, "resolve_refund", block_executor)
    model = ScriptedModel(AIMessage(content="The reference was ORCHID."))
    third_inputs = iter(["What reference did I give you?", "/exit"])

    def after_recovery(label):
        assert label == "You> "
        return next(third_inputs)

    monkeypatch.setattr("builtins.input", after_recovery)
    assert await cli.chat(payment, **args, resume=thread) == 0
    third_output = capsys.readouterr().out
    assert f"[refund] {refund_receipt(committed)}" in second_output
    assert f"[refund] {refund_receipt(committed)}" in third_output
    assert "[recovery] Found the existing refund receipt." in third_output
    assert "[review]" not in third_output
    assert "Agent> The reference was ORCHID." in third_output
    history = [message.text for message in model.inputs[0]]
    assert "Remember reference ORCHID." in history
    assert refund_receipt(committed) in history
    assert "I already approved." not in history
    assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 799
    trace = payment.with_name(f"{payment.name}.trajectory.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in trace.splitlines()]
    correlated = [e for e in events if e.get("proposal_id") == proposal_id]
    assert len({e["run_id"] for e in correlated}) == 1
    assert {e["conversation_id"] for e in events} == {thread}
    assert len({e["run_id"] for e in events if e["event_type"] == "run" and e["outcome"] == "started"}) == 3
    assert sum(e["event_type"] == "approval_interrupt" for e in correlated) == 1
    assert sum(e["event_type"] == "refund" and e["outcome"] == "executed" for e in correlated) == 1
    assert sum(e["outcome"] == "receipt_recovered" for e in correlated) == 1
    approval = next(e for e in correlated if e["event_type"] == "human_decision" and e["outcome"] == "approved")
    assert approval["wait_ms"] >= 0
    assert "ORCHID" not in trace and "offline-test-placeholder" not in trace


@pytest.mark.parametrize(("approve", "terminal"), [(False, "REJECTED"), (True, "FAILED")])
async def test_restore_rejected_and_failed_proposals(store, approve, terminal):
    payment, checkpoints, thread = store
    session = AsyncMock(spec=ClientSession)
    prepared = prepare_refund(payment, DEMO_MERCHANT, thread, "txn_001", 300)
    session.call_tool.return_value = CallToolResult(content=[], structuredContent=prepared)
    model = ScriptedModel(AIMessage(content="", tool_calls=[
        tool_call("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 300}),
    ]))
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False) as saver:
        graph = graph_for(model, saver, payment, session)
        paused = await run_request(graph, thread, "Prepare a refund.")
        assert paused["__interrupt__"]
        proposal = (await restore_review(graph, payment, DEMO_MERCHANT, thread)).proposal
        if approve:
            with closing(sqlite3.connect(payment)) as connection, connection:
                connection.execute("UPDATE transactions SET status = 'pending' WHERE transaction_id = 'txn_001'")
        receipt = resolve_refund(payment, DEMO_MERCHANT, thread, HumanRefundDecision(proposal, approve))
        assert receipt.status == terminal

    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=True) as saver:
        graph = graph_for(ScriptedModel(), saver, payment)
        assert await restore_review(graph, payment, DEMO_MERCHANT, thread) == receipt
        result = await resume_request(graph, thread, proposal.proposal_id)
        assert (result["model_turns"], result["tool_calls"]) == (1, 1)
        assert result["messages"][-1].text == refund_receipt(receipt)
        assert await restore_review(graph, payment, DEMO_MERCHANT, thread) is None
    assert get_transaction(payment, DEMO_MERCHANT, "txn_001").refunded_cents == 499


@pytest.mark.parametrize(("prior_calls", "expected_calls"), [(0, 2), (4, 5)])
async def test_transient_tool_retries_consume_request_budget(store, prior_calls, expected_calls):
    payment, checkpoints, thread = store
    session = AsyncMock(spec=ClientSession)
    success = CallToolResult(content=[], structuredContent={"transactions": []})
    timeout = McpError(ErrorData(code=408, message="temporary timeout"))
    session.call_tool.side_effect = [success] * prior_calls + [timeout, success]
    model = ScriptedModel(AIMessage(content="", tool_calls=[
        tool_call("list_transactions", {}, str(i)) for i in range(prior_calls + 1)
    ]), AIMessage(content="Done."))
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False) as saver:
        result = await run_request(graph_for(model, saver, payment, session), thread, "List payments.")
    assert session.call_tool.await_count == result["tool_calls"] == expected_calls
    last_tool = result["messages"][-2]
    assert last_tool.status == ("success" if prior_calls == 0 else "error")


@pytest.mark.parametrize(("name", "attempts"), [("get_transaction", 2), ("prepare_refund", 1)])
async def test_timed_out_mcp_calls_are_cancelled(store, name, attempts):
    payment, checkpoints, thread = store
    session = AsyncMock(spec=ClientSession)
    cancelled = []

    async def stall(*_, **__):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    session.call_tool.side_effect = stall
    model = ScriptedModel(AIMessage(content="", tool_calls=[tool_call(name, {})]), AIMessage(content="Done."))
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False) as saver:
        result = await run_request(graph_for(model, saver, payment, session, mcp_timeout=0.01), thread, "Use the tool.")
    assert (session.call_tool.await_count, result["tool_calls"], len(cancelled)) == (attempts, attempts, attempts)
    assert result["messages"][-2].text == "The payment tool timed out."
    assert not result.get("__interrupt__")
    assert len(model.inputs) == (1 if name == "prepare_refund" else 2)


async def test_llm_timeout_ends_turn_without_retry(store):
    payment, checkpoints, thread = store
    model = ScriptedModel()
    async def stall(_):
        await asyncio.Event().wait()

    model.ainvoke = AsyncMock(side_effect=stall)
    async with open_conversation(checkpoints, payment, DEMO_MERCHANT, thread, resume=False) as saver:
        result = await run_request(graph_for(model, saver, payment, llm_timeout=0.01), thread, "List payments.")
    assert model.ainvoke.await_count == result["model_turns"] == 1
    assert result["tool_calls"] == 0
    assert "timed out" in result["messages"][-1].text
