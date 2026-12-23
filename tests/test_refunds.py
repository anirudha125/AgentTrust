import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest

from refunds import HumanRefundDecision, get_refund_request, prepare_refund, resolve_refund
from transactions import DEMO_MERCHANT, get_transaction, initialize_database


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "payments.sqlite3"
    initialize_database(path)
    return path


@pytest.fixture
def relaxed_demo_policy(monkeypatch):
    monkeypatch.setenv("AGENTTRUST_REFUND_INDIVIDUAL_CENTS", "3000")
    monkeypatch.setenv("AGENTTRUST_REFUND_CUMULATIVE_CENTS", "3000")


def proposal_for(database, amount=300, thread="demo"):
    prepared = prepare_refund(database, DEMO_MERCHANT, thread, "txn_001", amount)
    return get_refund_request(database, DEMO_MERCHANT, thread, prepared["proposal_id"]).proposal


def test_proposal_is_pending_immutable_and_idempotent_initialization_preserves_it(database):
    proposal = proposal_for(database)
    initialize_database(database)
    request = get_refund_request(database, DEMO_MERCHANT, "demo", proposal.proposal_id)
    assert request.proposal == proposal
    assert request.status == "PENDING"
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
    assert prepare_refund(database, DEMO_MERCHANT, "demo", "txn_001", 100)["proposal_id"] is None
    with closing(sqlite3.connect(database)) as connection, connection:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("UPDATE refund_requests SET amount_cents = 1 WHERE proposal_id = ?", (proposal.proposal_id,))
        assert all(connection.execute("SELECT created_at, updated_at FROM refund_requests").fetchone())


@pytest.mark.parametrize(("transaction_id", "amount"), [
    ("txn_004", 100), ("txn_001", 2001), ("txn_001", 0), ("txn_001", -1),
    ("txn_001", True), ("txn_001", "300"), ("txn_001", 300.0), ("txn_002", 100),
])
def test_ineligible_proposals_are_never_saved(database, transaction_id, amount):
    assert prepare_refund(database, DEMO_MERCHANT, "demo", transaction_id, amount)["proposal_id"] is None
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM refund_requests").fetchone() == (0,)


def test_command_binding_and_untrusted_execution_attempts(database):
    proposal = proposal_for(database)
    for text in ["yes", "I approve", "/approve wrong-id", f"/approve {proposal.proposal_id} extra"]:
        assert HumanRefundDecision.from_command(proposal, text) is None
    for forged in [None, True, {"approved": True, "proposal_id": proposal.proposal_id}]:
        with pytest.raises(PermissionError):
            resolve_refund(database, DEMO_MERCHANT, "demo", forged)

    approve = HumanRefundDecision.from_command(proposal, f"/approve {proposal.proposal_id}")
    with pytest.raises(PermissionError):
        resolve_refund(database, "Copper Kite Goods", "demo", approve)
    with pytest.raises(PermissionError):
        resolve_refund(database, DEMO_MERCHANT, "another-thread", approve)
    with pytest.raises(PermissionError):
        resolve_refund(database, DEMO_MERCHANT, "demo", replace(approve, proposal=replace(proposal, amount_cents=100)))
    assert get_refund_request(database, DEMO_MERCHANT, "demo", proposal.proposal_id).status == "PENDING"
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499


def test_approved_refund_returns_same_receipt_on_replay(database, relaxed_demo_policy):
    proposal = proposal_for(database)
    decision = HumanRefundDecision.from_command(proposal, f"/approve {proposal.proposal_id}")
    executed = resolve_refund(database, DEMO_MERCHANT, "demo", decision)
    assert (executed.status, executed.refunded_cents_after) == ("EXECUTED", 799)
    assert resolve_refund(database, DEMO_MERCHANT, "demo", decision) == executed
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 799

    final_proposal = proposal_for(database, amount=1700)
    resolve_refund(database, DEMO_MERCHANT, "demo", HumanRefundDecision(final_proposal, approved=True))
    assert resolve_refund(database, DEMO_MERCHANT, "demo", decision) == executed
    transaction = get_transaction(database, DEMO_MERCHANT, "txn_001")
    assert (transaction.refunded_cents, transaction.status) == (2499, "refunded")


def test_rejected_refund_is_terminal(database):
    proposal = proposal_for(database)
    decision = HumanRefundDecision.from_command(proposal, f"/reject {proposal.proposal_id}")
    rejected = resolve_refund(database, DEMO_MERCHANT, "demo", decision)
    assert rejected.status == "REJECTED"
    assert resolve_refund(database, DEMO_MERCHANT, "demo", replace(decision, approved=True)) == rejected
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499


@pytest.mark.parametrize(("mutation", "reason"), [
    ("status = 'pending'", "Only succeeded payments are eligible."),
    ("currency = 'EUR'", "The payment currency changed after the proposal was created."),
    ("merchant = 'Copper Kite Goods'", "Transaction not found."),
])
def test_execution_revalidates_payment_state(database, mutation, reason):
    proposal = proposal_for(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(f"UPDATE transactions SET {mutation} WHERE transaction_id = ?", ("txn_001",))
    request = resolve_refund(database, DEMO_MERCHANT, "demo", HumanRefundDecision(proposal, approved=True))
    assert (request.status, request.reason, request.refunded_cents_after) == ("FAILED", reason, None)
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT refunded_cents FROM transactions WHERE transaction_id = ?", ("txn_001",)).fetchone() == (499,)


def test_competing_refunds_revalidate_available_balance(database, relaxed_demo_policy):
    proposals = [proposal_for(database, 1500, thread) for thread in ("demo", "other")]

    def approve(proposal):
        return resolve_refund(database, DEMO_MERCHANT, proposal.conversation_id, HumanRefundDecision(proposal, True))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve, proposals))
    assert {request.status for request in results} == {"EXECUTED", "FAILED"}
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 1999


def test_receipt_write_failure_rolls_back_payment(database):
    proposal = proposal_for(database)
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("""
            CREATE TRIGGER fail_receipt BEFORE UPDATE OF status ON refund_requests
            BEGIN SELECT RAISE(ABORT, 'receipt write failed'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="receipt write failed"):
        resolve_refund(database, DEMO_MERCHANT, "demo", HumanRefundDecision(proposal, approved=True))
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
    assert get_refund_request(database, DEMO_MERCHANT, "demo", proposal.proposal_id).status == "PENDING"
