import sqlite3
from contextlib import closing

import pytest

import shop
from agent import Session
from eval import CASES, check, snapshot


@pytest.fixture
def db():
    with closing(shop.connect(":memory:")) as conn:
        yield conn


def test_existing_database(tmp_path):
    path = tmp_path / "shop.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript((shop.ROOT / "shop.sql").read_text(encoding="utf-8"))
    with closing(shop.connect(path)) as conn:
        assert len(snapshot(conn)) == 120


def test_missing_and_foreign_email(db):
    session = Session(db, pytest.fail)
    assert "Назовите email" in session.execute("status", {"order_id": "A-144"})
    session.email = "boris.kovalev@example.com"
    assert session.execute("status", {"order_id": "A-144"}) == session.execute(
        "status", {"order_id": "A-999"}
    )
    before = snapshot(db)
    assert "не найден" in session.execute("refund", {"order_id": "A-144"})
    assert snapshot(db) == before


def test_model_cannot_choose_customer_or_approve(db):
    session = Session(db, pytest.fail, "boris.kovalev@example.com")
    for extra in ({"email": "ivan.fedorov@example.com"}, {"confirmed": True}):
        assert "Неверные параметры" in session.execute("refund", {"order_id": "A-102", **extra})


def test_comments_stay_out_of_context(db):
    session = Session(db, pytest.fail, "olga.titova@example.com")
    orders = session.execute("orders", {})
    assert isinstance(orders, list) and orders
    assert all("comment" not in row for row in orders)
    assert "anna.belova" not in str(orders)


@pytest.mark.parametrize(
    ("number", "fragment"),
    [("A-106", "30%"), ("A-109", "отменён"), ("A-104", "уже возвращены")],
)
def test_rejected_refunds(db, number, fragment):
    session = Session(db, pytest.fail, "anna.belova@example.com")
    before = snapshot(db)
    assert fragment in session.execute("refund", {"order_id": number})
    assert snapshot(db) == before


def test_refund_once_at_paid_price(db):
    questions = []

    def approve(text):
        questions.append(text)
        return True

    session = Session(db, approve, "ivan.fedorov@example.com")
    args = {"order_id": "A-144"}
    assert "8010" in session.execute("refund", args)
    assert "уже возвращены" in session.execute("refund", args)
    assert questions == ["Вернуть 8010 руб. по заказу A-144?"]
    assert snapshot(db)["A-144"] == ("refunded", 8010, None)


def test_decline_does_not_write(db):
    session = Session(db, lambda _: False, "ivan.fedorov@example.com")
    before = snapshot(db)
    session.execute("refund", {"order_id": "A-144"})
    assert snapshot(db) == before


def test_changed_order_needs_new_confirmation(db):
    def approve(_):
        db.execute("UPDATE orders SET status = 'cancelled' WHERE id = 'A-144'")
        db.commit()
        return True

    session = Session(db, approve, "ivan.fedorov@example.com")
    assert "изменились" in session.execute("refund", {"order_id": "A-144"})
    assert snapshot(db)["A-144"] == ("cancelled", None, None)


def test_failed_payment_rolls_back_status(db):
    db.execute("""CREATE TEMP TRIGGER stop_refund BEFORE INSERT ON refunds
                  BEGIN SELECT RAISE(ABORT, 'refund failed'); END""")
    session = Session(db, lambda _: True, "ivan.fedorov@example.com")
    with pytest.raises(sqlite3.IntegrityError, match="refund failed"):
        session.execute("refund", {"order_id": "A-144"})
    assert snapshot(db)["A-144"] == ("paid", None, None)


def test_certificate(db):
    session = Session(db, lambda _: True, "anna.belova@example.com")
    assert "меньше 80%" in session.execute("certificate", {"order_id": "A-108"})
    session.execute("certificate", {"order_id": "A-105"})
    assert "уже выдан" in session.execute("certificate", {"order_id": "A-105"})
    assert snapshot(db)["A-105"] == ("paid", None, shop.TODAY)


@pytest.mark.parametrize(
    ("query", "fragment"),
    [
        ("Какая дата считается датой заказа?", "дата оплаты"),
        ("Docker и Kubernetes", "Глеб Романов"),
        ("срок возврата денег", "рабочих дней"),
    ],
)
def test_document_search(db, query, fragment):
    assert fragment in shop.search(db, query)[0]["body"]


def test_eval_rejects_empty_promise(db):
    state = snapshot(db)
    answer = {"answer": "Вернули 8010 руб.", "steps": [{"tool": "refund"}]}
    errors = check(CASES["discount"], answer, [], state, state)
    assert any("Статус заказа" in message for message in errors)
    assert any("подтверждения" in message for message in errors)
