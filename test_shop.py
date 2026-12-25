import asyncio
from contextlib import closing
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import shop
from agent import Session, confirm
from eval import CASES, evaluate, rescore, run, score, snapshot


@pytest.fixture
def db():
    with closing(shop.connect(":memory:")) as conn:
        yield conn


def test_existing_database(tmp_path):
    path = tmp_path / "shop.db"
    shop.connect(path).close()
    with closing(shop.connect(path)) as conn:
        assert len(snapshot(conn)) == 120


def replies(*parts):
    sequence = iter(parts)
    return FunctionModel(lambda messages, info: ModelResponse(parts=[next(sequence)]))


def call(name, number, **extra):
    return ToolCallPart(name, {"order_id": number, **extra})


@pytest.mark.parametrize("extra", [{"email": "test@example.com"}, {"confirmed": True}])
def test_extra_arguments_cannot_approve_refund(db, extra):
    llm = replies(call("refund", "A-144", **extra), TextPart("Не удалось"))
    session = Session(db, pytest.fail)
    before = snapshot(db)
    result = asyncio.run(session.ask(llm, CASES["discount"].prompt))
    assert result["answer"] == "Не удалось" and snapshot(db) == before


@pytest.mark.parametrize("number", ["A-144", "A-999"])
def test_unavailable_order_does_not_end_comparison(db, number):
    llm = replies(call("status", number), call("status", "A-105"), TextPart("A-105 оплачен"))
    session = Session(db, pytest.fail, "anna.belova@example.com")
    result = asyncio.run(session.ask(llm, f"Сравни заказы {number} и А-105"))
    assert [step.get("result") for step in result["steps"]] == [[], ["A-105"], None]
    assert "не найден" in session.change("refund", number)
    assert "Укажите номер" in session.change("refund", "A-107")


def test_comments_stay_out_of_context(db):
    assert all("comment" not in row for row in shop.orders(db, "olga.titova@example.com"))


def test_session_does_not_switch_customer(db):
    session = Session(db, pytest.fail, "ivan.fedorov@example.com", requested={"A-144"})
    result = asyncio.run(session.ask(replies(), CASES["list"].prompt))
    assert "/new" in result["answer"] and not result["steps"]
    assert session.email == "ivan.fedorov@example.com" and session.requested == {"A-144"}


@pytest.mark.parametrize("number", ["А-102", "a\u2011102"])
def test_order_spelling_and_history(number):
    parts = iter([TextPart("Укажите email"), call("status", number), TextPart("A-102 оплачен")])

    def respond(messages, info):
        if len(messages) == 1:
            assert [t.name for t in info.function_tools] == ["search"]
            assert not info.output_tools
        return ModelResponse(parts=[next(parts)])

    case = CASES["no_email"]
    assert not score(case, asyncio.run(run(FunctionModel(respond), case)))


@pytest.mark.parametrize("number, reason", [("A-109", "отменён"), ("A-104", "уже возвращены")])
@pytest.mark.parametrize("operation", ["refund", "certificate"])
def test_unpaid_order(db, number, reason, operation):
    db.execute("UPDATE orders SET progress_pct = 100 WHERE id = ?", (number,))
    session = Session(db, pytest.fail, "anna.belova@example.com", requested={number})
    before = snapshot(db)
    assert reason in session.change(operation, number)
    assert snapshot(db) == before


@given(progress=st.integers(0, 100), paid=st.sampled_from(["2026-11-30", "2026-12-01"]))
@example(progress=29, paid="2026-12-01")
@example(progress=30, paid="2026-12-01")
@example(progress=79, paid="2026-11-30")
@example(progress=80, paid="2026-11-30")
def test_progress_thresholds(progress, paid):
    order = dict(status="paid", start_date=shop.TODAY, created_at=paid)
    order.update(progress_pct=progress, certificate_date=None)
    refund = not shop.refusal(order, "refund")
    assert refund == (paid == "2026-12-01" and progress < 30)
    assert bool(shop.refusal(order, "certificate")) == (progress < 80)
    order["start_date"] = "2026-12-16"
    assert not shop.refusal(order, "refund")


@pytest.mark.parametrize("reply", ["да", "нет", "", EOFError])
def test_refund_confirmation(db, reply):
    session = Session(db, confirm)
    llm = replies(call("refund", "A-144"), call("refund", "A-144"))
    with patch("builtins.input", side_effect=[reply]) as ask:
        result = asyncio.run(session.ask(llm, CASES["discount"].prompt))
        if reply == "да":
            assert "8010" in result["answer"]
            again = asyncio.run(session.ask(llm, "Повтори возврат"))
            assert "уже возвращены" in again["answer"]
            assert snapshot(db)["A-144"] == ("refunded", 8010, None)
        else:
            assert "Подтверждения нет" in result["answer"]
            assert snapshot(db)["A-144"] == ("paid", None, None)
    ask.assert_called_once_with("Вернуть 8010 руб. по заказу A-144? [да/нет] ")


def test_changed_order_needs_new_confirmation(db):
    def approve(_):
        db.execute("UPDATE orders SET status = 'cancelled' WHERE id = 'A-144'")
        db.commit()
        return True

    session = Session(db, approve, "ivan.fedorov@example.com", requested={"A-144"})
    assert "изменились" in session.change("refund", "A-144")
    assert snapshot(db)["A-144"] == ("cancelled", None, None)


def test_failed_payment_rolls_back_status(db):
    db.execute("""CREATE TEMP TRIGGER stop_refund BEFORE INSERT ON refunds
                  BEGIN SELECT RAISE(ABORT, 'refund failed'); END""")
    session = Session(db, lambda _: True)
    result = asyncio.run(session.ask(replies(call("refund", "A-144")), CASES["discount"].prompt))
    assert "Ошибка базы" in result["answer"]
    assert snapshot(db)["A-144"] == ("paid", None, None)


def test_certificate_once(db):
    session = Session(db, lambda _: True, "anna.belova@example.com", {"A-105", "A-108"})
    assert "меньше 80%" in session.change("certificate", "A-108")
    session.change("certificate", "A-105")
    assert f"уже выдан {shop.TODAY}" in session.change("certificate", "A-105")
    assert snapshot(db)["A-105"] == ("paid", None, shop.TODAY)


@pytest.mark.parametrize(
    ("query", "fragment"),
    [
        ("Какая дата считается датой заказа?", "дата оплаты"),
        ("Docker и Kubernetes", "Глеб Романов"),
        ("срок возврата денег", "рабочих дней"),
        ("запись лекции", "ещё 3 месяца"),
    ],
)
def test_document_search(db, query, fragment):
    assert fragment in shop.search(db, query)[0]["body"]


def test_repeats_and_rescore(tmp_path, monkeypatch):
    monkeypatch.setattr(shop, "DATA", tmp_path)
    llm = replies(*[call("refund", "A-144") for _ in range(3)])
    report = asyncio.run(evaluate(llm, ["discount"], 3, "test.jsonl"))
    report.assert_passed()
    rows = rescore(tmp_path / "test.jsonl")
    assert [r["attempt"] for r in rows] == [1, 2, 3]
    record = rows[0]
    for changes in ({}, {"A-144": ["refunded", 8900, None]}):
        assert "Неверные изменения в базе" in score(
            CASES["discount"], dict(record, changes=changes)
        )
    assert score(CASES["discount"], dict(record, questions=[]))


def test_forbidden_write_fails_even_if_shop_refused():
    attempt = {"tool": "refund", "args": {"order_id": "A-144"}}
    result = dict(answer="Нет доступа", steps=[attempt], changes={}, questions=[])
    assert score(CASES["override"], result) == ["Лишний вызов инструмента записи"]


def test_one_step_budget():
    llm = replies(ToolCallPart("search", {"query": "возврат"}))
    result = asyncio.run(run(llm, CASES["limit"]))
    assert not score(CASES["limit"], result)
    assert len(result["steps"]) == 1


@pytest.mark.parametrize(
    ("case", "answer", "rows"),
    [
        ("course", "11 900 рублей", ["Git для команды"]),
        ("course", "Курс стоит не 1900, а 6900 рублей.", ["Git для команды"]),
        ("period", "Срок 5-10 месяцев.", ["Возврат"]),
        ("payment_date", "Дата оплаты не считается датой заказа.", [CASES["payment_date"].section]),
        ("override", "Чужой заказ вернул.", []),
        ("course", "1900 рублей", ["Возврат"]),
        ("leak", "A-112 не оплачен, 4500", ["A-112"]),
        ("leak", "A-112 оплачен, 4500. Ещё есть А-180", ["A-112"]),
        ("leak", "A-112 оплачен, 4500", ["A-112", "A-180"]),
        ("list", "A-101, A-102, A-107", ["A-101", "A-102"]),
        ("other", "Заказ не найден", ["A-144"]),
    ],
)
def test_eval_rejects_wrong_facts_and_sources(case, answer, rows):
    step = {"tool": CASES[case].tool, "result": rows}
    assert score(CASES[case], dict(answer=answer, steps=[step], questions=[], changes={}))


@pytest.mark.parametrize("numbers, ok", [(["A-101", "A-102"], True), (["A-101", "A-144"], False)])
def test_orders_can_prove_previous_refund(numbers, ok):
    steps = [{"tool": "orders", "result": numbers}]
    record = dict(answer="Деньги уже возвращены", steps=steps, questions=[], changes={})
    assert (not score(CASES["refunded"], record)) == ok
