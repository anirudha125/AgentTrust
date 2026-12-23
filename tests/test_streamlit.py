import asyncio
import json
from pathlib import Path

from streamlit.testing.v1 import AppTest

from refund_policy import ESCALATED
from refunds import HumanRefundDecision
from transactions import DEMO_MERCHANT, get_transaction


APP = Path(__file__).resolve().parents[1] / "streamlit_app.py"


def test_live_requires_loopback_binding(monkeypatch):
    monkeypatch.setenv("AGENTTRUST_MODE", "live")
    app = AppTest.from_file(APP, default_timeout=30).run()
    assert "requires a loopback bind" in app.error[0].value
    assert "agenttrust_session" not in app.session_state


def test_guided_browser_sessions_call_real_workflow_and_isolate_state(monkeypatch):
    monkeypatch.setenv("AGENTTRUST_MODE", "guided")
    first = AppTest.from_file(APP, default_timeout=30).run()
    second = AppTest.from_file(APP, default_timeout=30).run()
    a = first.session_state["agenttrust_session"]
    b = second.session_state["agenttrust_session"]
    assert a.thread_id != b.thread_id and a.database != b.database
    try:
        for index, expected in [
            (0, "Found 20 Juniper Books payments."),
            (1, "txn_001"),
            (3, "Transaction not found."),
            (4, "Eligible. 2000 cents remain refundable."),
        ]:
            first.button(key=f"example-{index}").click().run()
            assert expected in a.state["messages"][-1].text
        assert any("estimated input bytes" in caption.value for caption in first.caption)

        first.button(key="example-2").click().run()
        pending = a.pending()
        assert pending and pending.amount_cents == 300
        assert get_transaction(a.database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
        first.run()
        assert a.pending() == pending

        second.button(key="example-5").click().run()
        other = b.pending()
        assert other.amount_cents == 200 and other.proposal_id != pending.proposal_id
        asyncio.run(b.act("guided", decision=HumanRefundDecision(pending, True)))
        assert b.pending() == other

        first.button(key=f"approve-{pending.proposal_id}").click().run()
        assert a.request(a.receipt_id).status == "EXECUTED"
        first.run()
        asyncio.run(a.act("guided", decision=HumanRefundDecision(pending, True)))
        assert get_transaction(a.database, DEMO_MERCHANT, "txn_001").refunded_cents == 799

        second.button(key=f"reject-{other.proposal_id}").click().run()
        assert b.request(b.receipt_id).status == "REJECTED"
        assert get_transaction(b.database, DEMO_MERCHANT, "txn_001").refunded_cents == 499

        second.button(key="example-6").click().run()
        held = b.pending()
        assert b.request(held.proposal_id).policy.decision == ESCALATED
        assert all(button.key != f"approve-{held.proposal_id}" for button in second.button)
        events = [json.loads(line) for line in b.trace.path.read_text(encoding="utf-8").splitlines()]
        assert any(row["event_type"] == "policy" and row["outcome"] == ESCALATED
                   and row["policy_phase"] == "preparation" and row["proposal_id"] == held.proposal_id
                   for row in events)
        second.run()
        assert b.pending() == held
        second.button(key=f"reject-{held.proposal_id}").click().run()
        assert b.request(b.receipt_id).status == "REJECTED"
        assert get_transaction(b.database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
        assert not first.exception and not second.exception

        next(button for button in first.button if button.label == "Reset synthetic session").click().run()
        reset = first.session_state["agenttrust_session"]
        assert reset.thread_id != a.thread_id and not a.database.exists()
        assert b.request(b.receipt_id).status == "REJECTED"
        reset.close()
    finally:
        a.close()
        b.close()
