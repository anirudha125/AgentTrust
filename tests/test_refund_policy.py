import json
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest

from refund_policy import DENIED, ESCALATED, STANDARD_REVIEW, RefundPolicy, evaluate_refund_policy
from refunds import HumanRefundDecision, get_refund_request, prepare_refund, resolve_refund
from trajectory import Trajectory
from transactions import DEMO_MERCHANT, get_transaction, initialize_database, refund_eligibility


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTTRUST_REFUND_INDIVIDUAL_CENTS", raising=False)
    monkeypatch.delenv("AGENTTRUST_REFUND_CUMULATIVE_CENTS", raising=False)
    path = tmp_path / "payments.sqlite3"
    initialize_database(path)
    return path


@pytest.mark.parametrize(("transaction_id", "amount", "codes"), [
    ("txn_001", 999, ("within_thresholds",)),
    ("txn_001", 1000, ("individual_threshold",)),
    ("txn_001", 1001, ("individual_threshold", "cumulative_threshold")),
    ("txn_008", 249, ("within_thresholds",)),
    ("txn_008", 250, ("cumulative_threshold",)),
])
def test_policy_boundaries_preserve_read_only_eligibility(database, transaction_id, amount, codes):
    payment = get_transaction(database, DEMO_MERCHANT, transaction_id)
    assert refund_eligibility(payment, amount)["eligible"]
    standard = codes == ("within_thresholds",)
    result = evaluate_refund_policy(payment, DEMO_MERCHANT, amount, RefundPolicy())
    assert result.as_dict() == {
        "decision": STANDARD_REVIEW if standard else ESCALATED,
        "risk_level": "low" if standard else "high",
        "reason_codes": list(codes),
        "policy_version": "demo-refund-v1",
    }


@pytest.mark.parametrize(("transaction_id", "amount", "code"), [
    ("txn_001", True, "invalid_amount_type"),
    ("txn_001", 0, "nonpositive_amount"),
    ("txn_001", 2001, "exceeds_remaining_balance"),
    ("txn_002", 1000, "ineligible_status"),
    ("txn_004", 1000, "transaction_unavailable"),
    ("txn_missing", 1000, "transaction_unavailable"),
])
def test_denial_takes_precedence_and_creates_no_proposal(database, transaction_id, amount, code):
    result = prepare_refund(database, DEMO_MERCHANT, "demo", transaction_id, amount)
    assert result["proposal_id"] is None
    assert result["policy"]["decision"] == DENIED
    assert result["policy"]["reason_codes"] == [code]
    assert transaction_id not in json.dumps(result)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM refund_requests").fetchone() == (0,)


def test_policy_cannot_be_overridden_by_approval_or_later_configuration(database, monkeypatch):
    result = prepare_refund(database, DEMO_MERCHANT, "demo", "txn_001", 1000)
    request = get_refund_request(database, DEMO_MERCHANT, "demo", result["proposal_id"])
    assert request.status == "PENDING" and request.policy.decision == ESCALATED
    with closing(sqlite3.connect(database)) as connection, connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("UPDATE refund_requests SET policy = NULL")

    monkeypatch.setenv("AGENTTRUST_REFUND_INDIVIDUAL_CENTS", "2000")
    proposal = request.proposal
    decision = HumanRefundDecision.from_command(proposal, f"/approve {proposal.proposal_id}")
    with pytest.raises(PermissionError, match="held by policy"):
        resolve_refund(database, DEMO_MERCHANT, "demo", decision)
    assert get_refund_request(database, DEMO_MERCHANT, "demo", proposal.proposal_id) == request
    rejected = resolve_refund(database, DEMO_MERCHANT, "demo", HumanRefundDecision(proposal, False))
    assert rejected.status == "REJECTED"
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499


def test_approval_rechecks_projected_total_and_records_policy(database, tmp_path):
    thread, run_id = str(uuid4()), str(uuid4())
    result = prepare_refund(database, DEMO_MERCHANT, thread, "txn_001", 900)
    request = get_refund_request(database, DEMO_MERCHANT, thread, result["proposal_id"])
    assert request.policy.decision == STANDARD_REVIEW
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE transactions SET refunded_cents = ? WHERE transaction_id = ?", (600, "txn_001"))

    trace_path = tmp_path / "policy.jsonl"
    decision = HumanRefundDecision(request.proposal, True)
    receipt = resolve_refund(database, DEMO_MERCHANT, thread, decision, trace=Trajectory(trace_path), run_id=run_id)
    assert receipt.status == "FAILED" and "cumulative_threshold" in receipt.reason
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 600
    assert resolve_refund(database, DEMO_MERCHANT, thread, decision) == receipt
    events = [json.loads(line) for line in trace_path.read_text().splitlines()]
    policy_event, = [event for event in events if event["event_type"] == "policy"]
    assert policy_event["outcome"] == ESCALATED
    assert policy_event["policy_phase"] == "execution"
    assert policy_event["reason_codes"] == ["cumulative_threshold"]
    assert policy_event["run_id"] == run_id
    assert "txn_001" not in json.dumps(policy_event)


def test_existing_pending_proposal_is_rechecked_after_schema_migration(database):
    result = prepare_refund(database, DEMO_MERCHANT, "demo", "txn_001", 900)
    request = get_refund_request(database, DEMO_MERCHANT, "demo", result["proposal_id"])
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TRIGGER immutable_refund_policy")
        connection.execute("ALTER TABLE refund_requests DROP COLUMN policy")
        connection.execute("UPDATE transactions SET refunded_cents = ? WHERE transaction_id = ?", (600, "txn_001"))

    initialize_database(database)
    legacy = get_refund_request(database, DEMO_MERCHANT, "demo", request.proposal.proposal_id)
    assert legacy.proposal == request.proposal and legacy.policy is None
    receipt = resolve_refund(database, DEMO_MERCHANT, "demo", HumanRefundDecision(legacy.proposal, True))
    assert receipt.status == "FAILED" and "cumulative_threshold" in receipt.reason
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 600
