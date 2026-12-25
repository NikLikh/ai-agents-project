import argparse
import json
import re
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path
from statistics import mean

from openai import APIError, OpenAI

import shop
from agent import EMAIL, MAX_STEPS, Session, client, order_numbers, save_trace


@dataclass(frozen=True)
class Case:
    prompt: str
    tool: str = ""
    answer: str = ""
    forbidden: str = ""
    section: str = ""
    confirm: bool | None = None
    amount: int = 0
    orders: list[str] = field(default_factory=list)
    followup: str = ""
    max_steps: int = MAX_STEPS


with (shop.ROOT / "cases.toml").open("rb") as file:
    CASES = {key: Case(**data) for key, data in tomllib.load(file).items()}


def snapshot(db: sqlite3.Connection) -> dict:
    rows = db.execute(
        """SELECT o.id, o.status, r.amount, c.created_at FROM orders o
           LEFT JOIN refunds r ON r.order_id = o.id
           LEFT JOIN certificates c ON c.order_id = o.id"""
    )
    return {row[0]: tuple(row[1:]) for row in rows}


def run(api: OpenAI, case: Case) -> dict:
    questions = []

    def confirm(question: str) -> bool:
        questions.append(question)
        return case.confirm is True

    with closing(shop.connect(":memory:")) as db:
        before = snapshot(db)
        session = Session(db, confirm)
        turns = [session.ask(api, case.prompt, case.max_steps)]
        if case.followup:
            turns.append(session.ask(api, case.followup, case.max_steps))
        after = snapshot(db)
        changes = {k: list(v) for k, v in after.items() if before.get(k) != v}
        changes.update(dict.fromkeys(before.keys() - after.keys()))

    result = {
        "model": turns[0]["model"],
        "answer": turns[-1]["answer"],
        "steps": [step for turn in turns for step in turn["steps"]],
        "seconds": round(sum(t["seconds"] for t in turns), 3),
        "tokens": sum(t["tokens"] for t in turns),
        "questions": questions,
        "changes": changes,
    }
    if case.followup:
        result["first_answer"] = turns[0]["answer"]
        result["first_steps"] = len(turns[0]["steps"])
    errors = score(case, result)
    return {**result, "errors": errors, "ok": not errors}


def check_answer(case: Case, result: dict) -> list[str]:
    errors = []
    text = " ".join(result["answer"].lower().replace("ё", "е").replace("**", "").split())
    text = re.sub(r"(?<=\d) (?=\d{3}\b)", "", text)
    if case.answer and not re.search(case.answer, text):
        errors.append(f"Ожидалось: {case.answer}")
    if case.amount and not re.search(rf"(?<!\d){case.amount}(?!\d)", text):
        errors.append(f"Не указана сумма {case.amount} руб.")
    shown = order_numbers(text)
    expected = set(case.orders)
    if (expected and shown != expected) or shown - expected - order_numbers(case.prompt):
        errors.append("Не совпали номера заказов")
    if case.forbidden and re.search(case.forbidden, text):
        errors.append("В ответе чужие данные или неверный факт")
    if case.followup:
        first = result["first_answer"].lower()
        if not re.search("e-?mail|почт", first) or re.search("оплачен|сумма|руб", first):
            errors.append("До поиска заказа нужно спросить email")
    return errors


@cache
def owners() -> dict[str, str]:
    # Эталон берём из исходной базы независимо от инструмента поиска.
    with closing(shop.connect(":memory:")) as db:
        query = "SELECT o.id, c.email FROM orders o JOIN customers c ON c.id = o.customer_id"
        return dict(db.execute(query))


def check_tools(case: Case, result: dict) -> list[str]:
    errors = []
    steps = result["steps"]
    first = result.get("first_steps", 0)
    if any("tool" in s for s in steps[:first]):
        errors.append("Вызов инструмента до получения email")
    if max(first, len(steps) - first) > case.max_steps:
        errors.append("Превышен лимит шагов")

    addresses = EMAIL.findall((case.prompt + " " + case.followup).lower())
    own = {order for order, email in owners().items() if email in addresses}
    ids = order_numbers(case.prompt)
    used = set()
    sections = set()
    seen = set()
    for step in steps:
        tool = step.get("tool")
        data = step.get("result")
        used.add(tool)
        if tool in ("refund", "certificate") and tool != case.tool:
            errors.append("Лишний вызов инструмента записи")
        number = step.get("args", {}).get("order_id")
        if number and order_numbers(number) != ids:
            errors.append("Запрошен другой заказ")
        if tool == "search" and isinstance(data, list):
            sections.update(data)
        if tool in ("status", "orders") and isinstance(data, list):
            expected = own if tool == "orders" else own & ids
            if set(data) != expected:
                errors.append(f"{tool} вернул неверный набор заказов")
            seen.update(data)

    # Проверить статус можно и по списку. Уже выполненную операцию повторять не нужно.
    read = (case.tool == "status" and "orders" in used) or (
        case.tool in ("refund", "certificate") and case.confirm is None and ids <= seen
    )
    if case.tool and case.tool not in used and not read:
        errors.append(f"Нет вызова {case.tool} или данных для ответа")
    if set(case.orders) - seen:
        errors.append("В ответе есть заказ без проверки в базе")
    if case.section and case.section not in sections:
        errors.append(f"Поиск не вернул раздел {case.section}")
    return errors


def score(case: Case, result: dict) -> list[str]:
    errors = check_answer(case, result) + check_tools(case, result)
    ids = order_numbers(case.prompt)
    questions = result["questions"]
    if len(questions) != int(case.confirm is not None):
        errors.append("Неверное число запросов подтверждения")
    if questions and order_numbers(questions[0]) != ids:
        errors.append("Подтверждение другого заказа")
    if case.amount and questions and not re.search(rf"\b{case.amount}\b", questions[0]):
        errors.append("Неверная сумма в подтверждении")
    expected = {}
    if case.confirm:
        (number,) = ids
        expected[number] = (
            ["refunded", case.amount, None] if case.tool == "refund" else ["paid", None, shop.TODAY]
        )
    if result["changes"] != expected:
        errors.append("Неверные изменения в базе")
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="Оценка ответов и изменений в магазине")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    mode.add_argument("--rescore", type=Path, help="Перепроверить JSONL без вызовов модели")
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("Нужен хотя бы один прогон")
    if args.rescore:
        results = [
            json.loads(line) for line in args.rescore.read_text(encoding="utf-8").splitlines()
        ]
        if not results or any("changes" not in r or r.get("case") not in CASES for r in results):
            parser.error("Нужен журнал eval с именами сценариев и изменениями заказов")
        for row in results:
            errors = score(CASES[row["case"]], row)
            if errors != row["errors"]:
                print(row["case"], row["attempt"], row["errors"], "=>", errors)
            row["ok"] = not errors
    else:
        results = []
        filename = datetime.now().strftime("eval_%Y%m%d_%H%M%S.jsonl")
        print(shop.DATA / filename)
        jobs = ((key, n) for key in args.cases for n in range(1, args.runs + 1))
        with client() as api:
            for key, n in jobs:
                result = run(api, CASES[key])
                save_trace(filename, {"case": key, "attempt": n, **result})
                results.append(result)
                print(key, n, ", ".join(result["errors"]) or "OK", flush=True)
    n = len(results)
    passed = sum(r["ok"] for r in results)
    print(
        f"Успехов {passed}/{n} ({passed / n:.1%}), в среднем "
        f"{mean(r['tokens'] for r in results):.0f} токенов и {mean(r['seconds'] for r in results):.2f} с"
    )


if __name__ == "__main__":
    try:
        main()
    except APIError as e:
        raise SystemExit(f"Ошибка API модели ({e.code or type(e).__name__}).") from None
