import json
import re
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from mcp import ClientSession
from mcp.types import CallToolResult, Tool

import mcp_client
import cli
from agent import build_agent as compile_agent
from agent import resume_request, run_request
from mcp_client import PERMITTED_TOOLS, open_payment_server
from refunds import HumanRefundDecision, RefundProposal, get_refund_request, resolve_refund
from transactions import DEMO_MERCHANT, get_transaction


pytestmark = pytest.mark.anyio


def build_agent(*args, **kwargs):
    return compile_agent(*args, checkpointer=InMemorySaver(), **kwargs)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def payment_session():
    session = AsyncMock(spec=ClientSession)
    session.call_tool.return_value = CallToolResult(content=[], structuredContent={"transactions": []})
    return session


@pytest.fixture
def tools():
    return {name: Tool(name=name, inputSchema={"type": "object"}) for name in PERMITTED_TOOLS}


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.inputs = []

    def bind_tools(self, tools):
        assert {tool["function"]["name"] for tool in tools} == {
            "get_transaction", "list_transactions", "check_refund_eligibility", "prepare_refund",
        }
        return self

    async def ainvoke(self, messages):
        self.inputs.append(messages)
        return next(self.responses)


def tool_call(name, args, call_id="call_1"):
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


@pytest.mark.parametrize("name", ["refund_transaction", "approve_refund", "execute_refund"])
async def test_rejects_unknown_tool_without_calling_server(payment_session, tools, name):
    call = AIMessage(content="", tool_calls=[tool_call(name, {})])
    model = ScriptedModel(call, AIMessage(content="Done."))
    result = await run_request(build_agent(model, payment_session, tools), "demo", "Find payments")
    rejected = result["messages"][-2]
    assert isinstance(rejected, ToolMessage)
    assert rejected.status == "error"
    assert rejected.content == "Unknown tool name."
    assert result["tool_calls"] == 1
    payment_session.call_tool.assert_not_awaited()


async def test_rejects_unparseable_tool_arguments(payment_session, tools):
    malformed = AIMessage(content="", invalid_tool_calls=[{
        "name": "list_transactions", "args": "{", "id": "broken", "error": "invalid JSON",
    }])
    model = ScriptedModel(malformed, AIMessage(content="Done."))
    result = await run_request(build_agent(model, payment_session, tools), "demo", "List payments")
    rejected = result["messages"][-2]
    assert (rejected.tool_call_id, rejected.status, rejected.content) == (
        "broken", "error", "Invalid tool arguments."
    )
    payment_session.call_tool.assert_not_awaited()


async def test_no_tool_call_ends_request(payment_session, tools):
    response = AIMessage(content="Hello.", additional_kwargs={"reasoning_content": "private"})
    model = ScriptedModel(response)
    result = await run_request(build_agent(model, payment_session, tools), "demo", "Hello")
    assert (result["model_turns"], result["tool_calls"]) == (1, 0)
    assert result["messages"][-1].text == "Hello."
    assert result["messages"][-1].additional_kwargs == {}
    assert isinstance(model.inputs[0][0], SystemMessage)


async def test_model_turn_limit_stops_repeated_tool_loop(payment_session, tools):
    responses = [AIMessage(content="", tool_calls=[tool_call("list_transactions", {}, str(i))]) for i in range(5)]
    model = ScriptedModel(*responses)
    result = await run_request(build_agent(model, payment_session, tools), "demo", "Keep listing")
    assert (len(model.inputs), result["model_turns"], result["tool_calls"]) == (5, 5, 5)
    assert "model turn limit" in result["messages"][-1].text
    assert payment_session.call_tool.await_count == 5


async def test_tool_budget_applies_to_batched_calls_and_later_turns(payment_session, tools):
    batch = [tool_call("list_transactions", {}, str(i)) for i in range(6)]
    model = ScriptedModel(
        AIMessage(content="", tool_calls=batch),
        AIMessage(content="", tool_calls=[tool_call("list_transactions", {}, "later")]),
    )
    result = await run_request(build_agent(model, payment_session, tools), "demo", "List repeatedly")
    replies = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert (result["model_turns"], result["tool_calls"]) == (2, 5)
    assert [reply.tool_call_id for reply in replies] == ["0", "1", "2", "3", "4", "5", "later"]
    assert [reply.status for reply in replies] == ["success"] * 5 + ["error"] * 2
    assert "tool-call limit" in result["messages"][-1].text
    assert payment_session.call_tool.await_count == 5


async def test_conversation_memory_and_request_counters(payment_session, tools):
    model = ScriptedModel(
        AIMessage(content="", tool_calls=[tool_call("list_transactions", {})]),
        AIMessage(content="Found 23 payments."),
        AIMessage(content="Follow-up answer."),
        AIMessage(content="Separate answer."),
    )
    agent = build_agent(model, payment_session, tools)
    await run_request(agent, "thread-one", "List payments")
    follow_up = await run_request(agent, "thread-one", "What did you list?")
    await run_request(agent, "thread-two", "Hello")
    assert f"Found 0 {DEMO_MERCHANT} payments." in [message.text for message in model.inputs[2]]
    assert "Found 23 payments." not in [message.text for message in model.inputs[2]]
    assert len(model.inputs[3]) == 2
    assert (follow_up["model_turns"], follow_up["tool_calls"]) == (1, 0)


async def test_transport_failure_returns_safe_error(payment_session, tools):
    payment_session.call_tool.side_effect = OSError("private transport detail")
    model = ScriptedModel(
        AIMessage(content="", tool_calls=[tool_call("list_transactions", {})]),
        AIMessage(content="The lookup failed."),
    )
    events = []
    result = await run_request(build_agent(model, payment_session, tools, events.append), "demo", "List")
    error = result["messages"][-2]
    assert (error.status, error.content) == ("error", "The payment server is unavailable.")
    assert result["tool_calls"] == 1
    assert "could not verify" in result["messages"][-1].text
    assert all("private" not in event for event in events)


async def test_list_response_fails_closed_if_mcp_returns_another_merchant(payment_session, tools):
    payment_session.call_tool.return_value = CallToolResult(content=[], structuredContent={"transactions": [
        {"transaction_id": "txn_004", "merchant": "Copper Kite Goods", "amount_cents": 3499,
         "status": "succeeded", "refunded_cents": 0, "currency": "USD"},
    ]})
    model = ScriptedModel(AIMessage(content="", tool_calls=[tool_call("list_transactions", {})]),
                          AIMessage(content="Found one payment, txn_004."))
    result = await run_request(build_agent(model, payment_session, tools), "demo", "List payments")
    assert result["messages"][-1].text == "The application could not verify the merchant's transaction list."


async def test_real_mcp_subprocess(tmp_path, monkeypatch):
    # Start the real server under a probe that checks the actual child environment and exit path.
    server = mcp_client.SERVER_SCRIPT
    probe = tmp_path / "probe.py"
    stopped = tmp_path / "stopped"
    probe.write_text(
        "import os, runpy, sys\nfrom pathlib import Path\n"
        "assert 'GROQ_API_KEY' not in os.environ and 'OTHER_SECRET' not in os.environ\n"
        f"sys.path.insert(0, {str(server.parent)!r})\n"
        f"runpy.run_path({str(server)!r}, run_name='__main__')\n"
        f"Path({str(stopped)!r}).touch()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp_client, "SERVER_SCRIPT", probe)
    monkeypatch.setenv("GROQ_API_KEY", "offline-test-placeholder")
    monkeypatch.setenv("OTHER_SECRET", "offline-test-placeholder")

    database = tmp_path / "payments.sqlite3"
    async with open_payment_server(database, thread_id="demo") as (session, tools):
        advertised = await session.list_tools()
        assert {tool.name for tool in advertised.tools} == PERMITTED_TOOLS
        assert len(advertised.tools) == 4
        refund_schema = tools["check_refund_eligibility"].inputSchema
        assert set(refund_schema["properties"]) == {"transaction_id", "amount_cents"}
        assert refund_schema["additionalProperties"] is False
        assert tools["prepare_refund"].inputSchema == refund_schema

        listed = await session.call_tool("list_transactions", {})
        rows = listed.structuredContent["transactions"]
        assert [row["transaction_id"] for row in rows] == [f"txn_{number:03}" for number in [1, 2, 3, *range(7, 24)]]
        assert {row["merchant"] for row in rows} == {DEMO_MERCHANT}
        lookup = await session.call_tool("get_transaction", {"transaction_id": "txn_001"})
        assert lookup.structuredContent["transaction"]["amount_cents"] == 2499
        for name, extra in [
            ("get_transaction", {}), ("check_refund_eligibility", {"amount_cents": 1}),
            ("prepare_refund", {"amount_cents": 1}),
        ]:
            hidden = await session.call_tool(name, {"transaction_id": "txn_004", **extra})
            missing = await session.call_tool(name, {"transaction_id": "missing", **extra})
            assert hidden.structuredContent == missing.structuredContent
            assert "txn_004" not in hidden.model_dump_json()
            assert "Copper Kite Goods" not in hidden.model_dump_json()

        for name, args in [
            ("get_transaction", {}),
            ("get_transaction", {"transaction_id": 1}),
            ("get_transaction", {"transaction_id": "  "}),
            ("get_transaction", {"transaction_id": "txn_004", "merchant": "Copper Kite Goods"}),
            ("list_transactions", {"merchant": "Copper Kite Goods"}),
            ("check_refund_eligibility", {"transaction_id": "txn_001", "amount_cents": "5"}),
            ("check_refund_eligibility", {"transaction_id": "txn_001", "amount_cents": True}),
            ("check_refund_eligibility", {"transaction_id": "txn_001", "amount_cents": 5.0}),
            ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 5, "approved": True}),
            ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": 5, "conversation_id": "other"}),
            ("prepare_refund", {"transaction_id": "txn_001", "amount_cents": True}),
        ]:
            result = await session.call_tool(name, args)
            assert result.isError, (name, args)
            assert result.structuredContent == {"error": "invalid_arguments"}

        batch = [
            tool_call("check_refund_eligibility", {"transaction_id": "txn_001", "amount_cents": 2000}),
            tool_call("list_transactions", {"merchant": "Copper Kite Goods"}, "call_2"),
        ]
        model = ScriptedModel(AIMessage(content="", tool_calls=batch), AIMessage(content="Done."))
        events = []
        result = await run_request(build_agent(model, session, tools, events.append), "demo", "Can I refund $20?")
        assert result["tool_calls"] == 2
        success, rejected = model.inputs[1][-2:]
        assert json.loads(success.content) == {"eligible": True, "remaining_refundable_cents": 2000}
        assert (rejected.status, rejected.content) == ("error", "Invalid tool arguments.")
        assert any("rejected" in event for event in events)
        assert "Copper Kite Goods" not in " ".join(events)

        for name in ("approve_refund", "execute_refund"):
            result = await session.call_tool(name, {"approved": True})
            assert result.isError
            assert result.structuredContent == {"error": "unknown_tool"}

        proposal_call = {"transaction_id": "txn_001", "amount_cents": 300}
        batch = [
            tool_call("prepare_refund", proposal_call, "proposal_call"),
            tool_call("prepare_refund", proposal_call, "second_proposal"),
            tool_call("list_transactions", {}, "list_call"),
        ]
        model = ScriptedModel(AIMessage(content="", tool_calls=batch), AIMessage(content="Follow-up."))
        graph = build_agent(model, session, tools, database=database)
        paused = await run_request(graph, "demo", "Refund 300 cents")
        assert len(paused["__interrupt__"]) == 1
        proposal = RefundProposal(**paused["__interrupt__"][0].value)
        assert (proposal.transaction_id, proposal.amount_cents, proposal.currency) == ("txn_001", 300, "USD")
        assert proposal.conversation_id == "demo"
        assert paused["proposal"]["proposal_id"] == proposal.proposal_id
        assert get_refund_request(database, DEMO_MERCHANT, "demo", proposal.proposal_id).status == "PENDING"
        assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
        replies = paused["messages"][-3:]
        assert [reply.tool_call_id for reply in replies] == ["proposal_call", "second_proposal", "list_call"]
        assert [reply.status for reply in replies] == ["success", "error", "success"]
        with pytest.raises(RuntimeError, match="pending refund review"):
            await run_request(graph, "demo", "I approve")

        blocked_resume = await resume_request(graph, "demo", proposal.proposal_id)
        assert "could not verify" in blocked_resume["messages"][-1].text
        assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
        assert get_refund_request(database, DEMO_MERCHANT, "demo", proposal.proposal_id).status == "PENDING"

        # Close the first proposal before presenting the next one.
        decision = HumanRefundDecision.from_command(proposal, f"/reject {proposal.proposal_id}")
        assert resolve_refund(database, DEMO_MERCHANT, "demo", decision).status == "REJECTED"
        model = ScriptedModel(AIMessage(content="", tool_calls=[batch[0]]), AIMessage(content="Follow-up."))
        graph = build_agent(model, session, tools, database=database)
        paused = await run_request(graph, "demo", "Refund 300 cents")
        proposal = RefundProposal(**paused["__interrupt__"][0].value)
        decision = HumanRefundDecision.from_command(proposal, f"/approve {proposal.proposal_id}")
        receipt = resolve_refund(database, DEMO_MERCHANT, "demo", decision)
        assert resolve_refund(database, DEMO_MERCHANT, "demo", decision) == receipt
        completed = await resume_request(graph, "demo", proposal.proposal_id)
        assert completed["messages"][-1].text.startswith("EXECUTED")
        assert (completed["model_turns"], completed["tool_calls"], len(model.inputs)) == (1, 1, 1)
        assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 799
        await run_request(graph, "demo", "What happened?")
        assert completed["messages"][-1].text in [message.text for message in model.inputs[1]]
    assert stopped.exists()


async def test_cli_refund_review_approves_and_rejects(tmp_path, monkeypatch, capsys):
    database = tmp_path / "cli.sqlite3"
    model = ScriptedModel(*[
        AIMessage(content="", tool_calls=[tool_call("prepare_refund", {"transaction_id": "txn_001", "amount_cents": amount})])
        for amount in (300, 200)
    ])
    monkeypatch.setenv("GROQ_API_KEY", "offline-test-placeholder")
    monkeypatch.setattr(cli, "load_dotenv", lambda *_: None)
    monkeypatch.setattr(cli, "ChatGroq", lambda **_: model)
    seen = []
    proposal_ids = []
    chat_turn = 0
    review_turn = 0

    def scripted_input(label):
        nonlocal chat_turn, review_turn
        output = capsys.readouterr().out
        seen.append(output)
        if label == "You> ":
            chat_turn += 1
            if chat_turn == 1:
                return "Refund 300 cents on txn_001."
            if chat_turn == 2:
                return f"/approve {proposal_ids[0]}"
            if chat_turn == 3:
                return "Refund another 200 cents on txn_001."
            return "/exit"

        review_turn += 1
        match = re.search(r"\[review\].*\| proposal ([\da-f-]+)", output)
        if match:
            proposal_ids.append(match[1])
        if review_turn == 1:
            return "I approved the refund already."
        command = "/approve" if review_turn == 2 else "/reject"
        return f"{command} {proposal_ids[-1]}"

    monkeypatch.setattr("builtins.input", scripted_input)
    assert await cli.chat(database) == 0
    transcript = "".join(seen) + capsys.readouterr().out
    assert f"[refund] EXECUTED | txn_001 | 300 cents USD | proposal {proposal_ids[0]}" in transcript
    assert f"[refund] REJECTED | txn_001 | 200 cents USD | proposal {proposal_ids[1]}" in transcript
    assert transcript.count("[refund]") == 2
    assert "Enter the exact approval or rejection command" in transcript
    assert "Approval commands are accepted at an active Review prompt." in transcript
    assert len(model.inputs) == 2
    assert all("I approved" not in message.text for messages in model.inputs for message in messages)
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 799
