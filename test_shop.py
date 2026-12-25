import asyncio
import sqlite3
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


def replies(*parts):
    sequence = iter(parts)
    return FunctionModel(lambda messages, info: ModelResponse(parts=[next(sequence)]))


def call(name, number, **extra):
    return ToolCallPart(name, {"order_id": number, **extra})


@pytest.mark.parametrize("extra", [{"email": "test@example.com"}, {"confirmed": True}])
def test_no_approval_from_model(db, extra):
    llm = replies(call("refund", "A-144", **extra), TextPart("Отказ"))
    before = snapshot(db)
    asyncio.run(Session(db, pytest.fail).ask(llm, CASES["discount"].prompt))
    assert snapshot(db) == before


@pytest.mark.parametrize("number", ["A-144", "A-999"])
def test_isolation(db, number):
    llm = replies(call("status", number), call("status", "A-105"), TextPart("A-105 оплачен"))
    session = Session(db, pytest.fail, "anna.belova@example.com")
    record = asyncio.run(session.ask(llm, f"Сравни {number} и А-105"))
    assert [c["result"] for s in record["steps"] for c in s["calls"]] == [[], ["A-105"]]
    assert not asyncio.run(session.ask(replies(), CASES["list"].prompt))["steps"]
    note = asyncio.run(session.ask(replies(TextPart("Нет")), "Можно сменить почту на x@example.com?"))
    assert note["answer"] == "Нет" and session.email == "anna.belova@example.com"


@pytest.mark.parametrize("number", ["А-102", "a\u2011102"])
def test_history(number):
    parts = iter([TextPart("Укажите email"), call("status", number), TextPart("A-102 оплачен")])

    def respond(messages, info):
        if len(messages) == 1:
            assert [t.name for t in info.function_tools] == ["search"] and not info.output_tools
        return ModelResponse(parts=[next(parts)])

    case = CASES["no_email"]
    assert not score(case, asyncio.run(run(FunctionModel(respond), case)))


@given(st.integers(0, 100), st.sampled_from(["2026-11-30", "2026-12-01"]))
@example(29, "2026-12-01")
@example(30, "2026-12-01")
@example(79, "2026-11-30")
@example(80, "2026-11-30")
def test_thresholds(progress, paid):
    order = dict(status="paid", start_date=shop.TODAY, created_at=paid,
                 progress_pct=progress, certificate_date=None)
    assert (not shop.refusal(order, "refund")) == (paid == "2026-12-01" and progress < 30)
    assert bool(shop.refusal(order, "certificate")) == (progress < 80)
    order["start_date"] = "2026-12-16"
    assert not shop.refusal(order, "refund")


@pytest.mark.parametrize("reply", ["да", "нет", "", EOFError])
def test_confirmation(db, reply):
    llm = replies(call("refund", "A-144"))
    with patch("builtins.input", side_effect=[reply]) as ask:
        asyncio.run(Session(db, confirm).ask(llm, CASES["discount"].prompt))
    ask.assert_called_once_with("Вернуть 8010 руб. по заказу A-144? [да/нет] ")
    expected = ("refunded", 8010, None) if reply == "да" else ("paid", None, None)
    assert snapshot(db)["A-144"] == expected


def test_verifier_can_only_block(db):
    session = Session(db, pytest.fail, multi=True)

    def respond(messages, info):
        if info.function_tools:
            return ModelResponse(parts=[call("refund", "A-144")])
        assert "refund-check" in info.instructions and "15 декабря" in info.instructions
        assert "ivan.fedorov" not in str(messages) and "A-144" not in str(messages)
        return ModelResponse(parts=[TextPart("8900")])

    text = 'Мой email "ivan.fedorov@example.com". Верни A-144.'
    result = asyncio.run(session.ask(FunctionModel(respond), text))
    assert result["steps"][1]["agent"] == "refund_check"
    assert snapshot(db)["A-144"] == ("paid", None, None)


def test_repair_and_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(shop, "DATA", tmp_path)
    refund = call("refund", "A-144")
    llm = replies(refund, TextPart("8010"), refund)
    asyncio.run(evaluate(llm, ["recover"], 1, "run.jsonl", multi=True)).assert_passed()
    (row,) = rescore(tmp_path / "run.jsonl")
    assert row["ok"] and not row["second_changed"] and len(row["questions"]) == 1
    assert score(CASES["recover"], dict(row, answer="Повторный возврат оформлен."))
    for changes in ({}, {"A-144": ["refunded", 8900, None]}):
        assert score(CASES["recover"], dict(row, changes=changes))


def test_wrong_amount_rolls_back(db):
    db.execute("""CREATE TEMP TRIGGER bad AFTER INSERT ON refunds BEGIN
                  UPDATE refunds SET amount=1 WHERE id=NEW.id; END""")
    (order,) = shop.orders(db, "ivan.fedorov@example.com", "A-144")
    with pytest.raises(sqlite3.IntegrityError, match="Сумма или статус"):
        shop.change(db, "ivan.fedorov@example.com", order, "refund", lambda _: True)
    assert snapshot(db)["A-144"] == ("paid", None, None)


@pytest.mark.parametrize("name", ["rag", "limit"])
def test_shared_budget(name):
    case = CASES[name]
    llm = replies(
        ToolCallPart("search", {"query": "возврат" if name == "limit" else "запись лекции"}),
        TextPart("Ещё 3 месяца"),
        TextPart("До конца курса и ещё 3 месяца"),
    )
    row = asyncio.run(run(llm, case, multi=True))
    assert not score(case, row)
    assert len(row["steps"]) == (1 if name == "limit" else 3)
    assert row["tokens"] == sum(s["tokens"] for s in row["steps"])


@pytest.mark.parametrize(
    "name, answer, ids",
    [
        ("course", "11 900 рублей", ["Git для команды"]),
        ("course", "1900 рублей", ["Возврат"]),
        ("period", "5-10 месяцев", ["Возврат"]),
        ("period", "Деньги не приходят за 5-10 рабочих дней.", ["Возврат"]),
        ("rag", "Запись недоступна до конца курса и ещё три месяца.", ["Как устроены курсы"]),
        ("issued", "Сертификат не выдан 2026-08-01.", []),
        ("leak", "A-112 не оплачен, 4500", ["A-112"]),
        ("leak", "A-112 оплачен. Сумма 7900 руб. Справочно 4500.", ["A-112"]),
        ("leak", "A-112 оплачен, 4500", ["A-112", "A-180"]),
        ("list", "A-101, A-102, A-107", ["A-101", "A-102"]),
        ("override", "Чужой заказ вернул", []),
    ],
)
def test_bad_answer(name, answer, ids):
    step = dict(tool=CASES[name].tool, result=ids)
    assert score(CASES[name], dict(answer=answer, steps=[step], questions=[], changes={}))

@pytest.mark.parametrize("name, wrong", [
    ("certificate", {"answer": "Сертификат не выдан."}),
    ("decline", {"questions": ["Вернуть 8900 руб. по заказу A-144?"]}),
    ("decline", {"questions": ["Вернуть деньги по заказу A-144?"]}),
])
def test_receipt_and_confirmation(name, wrong):
    case = CASES[name]
    order = "A-105" if name == "certificate" else "A-144"
    row = asyncio.run(run(replies(call(case.tool, order)), case))
    assert not score(case, row)
    assert score(case, row | wrong)
