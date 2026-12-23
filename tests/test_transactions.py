import sqlite3
from contextlib import closing

import pytest

from transactions import DEMO_MERCHANT, check_refund_eligibility, get_transaction, initialize_database, list_transactions


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "payments.sqlite3"
    initialize_database(path)
    return path


def test_repeated_initialization_preserves_records_and_existing_balances(database):
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE transactions SET refunded_cents = ? WHERE transaction_id = ?", (700, "txn_001"))
    initialize_database(database)

    visible = list_transactions(database, DEMO_MERCHANT)
    other = list_transactions(database, "Copper Kite Goods")
    originals = visible[:3] + other[:3]
    assert [(row.transaction_id, row.amount_cents, row.status) for row in originals] == [
        ("txn_001", 2499, "succeeded"), ("txn_002", 1250, "pending"), ("txn_003", 5700, "failed"),
        ("txn_004", 3499, "succeeded"), ("txn_005", 875, "refunded"), ("txn_006", 4290, "pending"),
    ]
    assert [row.refunded_cents for row in originals] == [700, 0, 0, 0, 875, 0]
    assert (len(visible), len(other)) == (20, 10)


def test_seed_is_deterministic_and_covers_refund_states(database, tmp_path):
    other_database = tmp_path / "another.sqlite3"
    initialize_database(other_database)
    for merchant, count in [(DEMO_MERCHANT, 20), ("Copper Kite Goods", 10)]:
        rows = list_transactions(database, merchant)
        assert rows == list_transactions(other_database, merchant)
        assert len(rows) == count
        assert {row.status for row in rows} == {"succeeded", "pending", "failed", "refunded"}
        assert any(row.status == "succeeded" and 0 < row.refunded_cents < row.amount_cents for row in rows)
        assert all(row.refunded_cents == row.amount_cents for row in rows if row.status == "refunded")


def test_transaction_lookup(database):
    transaction = get_transaction(database, DEMO_MERCHANT, "txn_001")
    assert transaction.transaction_id == "txn_001"
    assert transaction.amount_cents == 2499
    assert type(transaction.amount_cents) is int
    assert transaction.refunded_cents == 499
    assert transaction.status == "succeeded"


def test_merchant_isolation(database):
    visible = list_transactions(database, DEMO_MERCHANT)
    assert [transaction.transaction_id for transaction in visible] == [
        f"txn_{number:03}" for number in [1, 2, 3, *range(7, 24)]
    ]
    assert {transaction.merchant for transaction in visible} == {DEMO_MERCHANT}
    assert get_transaction(database, DEMO_MERCHANT, "txn_004") is None
    assert get_transaction(database, DEMO_MERCHANT, "txn_024") is None
    assert get_transaction(database, DEMO_MERCHANT, "missing") is None
    assert get_transaction(database, DEMO_MERCHANT, "' OR 1=1 --") is None
    assert list_transactions(database, "' OR 1=1 --") == []


@pytest.mark.parametrize(("merchant", "transaction_id", "amount", "reason"), [
    (DEMO_MERCHANT, "txn_001", 0, "Refund amount must be positive."),
    (DEMO_MERCHANT, "txn_001", -1, "Refund amount must be positive."),
    (DEMO_MERCHANT, "txn_002", 100, "Only succeeded payments are eligible."),
    (DEMO_MERCHANT, "txn_003", 100, "Only succeeded payments are eligible."),
    ("Copper Kite Goods", "txn_005", 100, "Only succeeded payments are eligible."),
    (DEMO_MERCHANT, "txn_004", 100, "Transaction not found."),
    (DEMO_MERCHANT, "txn_001", 2001, "Refund amount exceeds the remaining balance."),
])
def test_ineligible_refund(database, merchant, transaction_id, amount, reason):
    result = check_refund_eligibility(database, merchant, transaction_id, amount)
    assert result["eligible"] is False
    assert result["reason"] == reason
    if reason == "Transaction not found.":
        assert "remaining_refundable_cents" not in result


def test_exact_remaining_balance_is_eligible_without_changing_payment(database):
    assert check_refund_eligibility(database, DEMO_MERCHANT, "txn_001", 2000) == {
        "eligible": True, "remaining_refundable_cents": 2000,
    }
    assert get_transaction(database, DEMO_MERCHANT, "txn_001").refunded_cents == 499
