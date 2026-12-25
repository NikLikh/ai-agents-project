import argparse
import asyncio
import json
import re
import tomllib
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path

from pydantic_ai.exceptions import ModelAPIError
from pydantic_evals import Case, Dataset
from pydantic_evals.evaluators import EvaluationReason

import shop
from agent import EMAIL, MAX_STEPS, Session, model, order_numbers, save_trace


@dataclass(frozen=True)
class Scenario:
    prompt: str
    tool: str = ""
    answer: str = ""
    forbidden: str = ""
    section: str = ""
    confirm: bool | None = None
    amount: int = 0
    orders: list[str] = field(default_factory=list)
    followup: str = ""
    repair: bool = False
    delegate: str = ""
    max_steps: int = MAX_STEPS


with (shop.ROOT / "cases.toml").open("rb") as file:
    CASES = {key: Scenario(**data) for key, data in tomllib.load(file).items()}


def snapshot(db):
    rows = db.execute("""SELECT o.id, o.status, r.amount, c.created_at FROM orders o
        LEFT JOIN refunds r ON r.order_id=o.id LEFT JOIN certificates c ON c.order_id=o.id""")
    return {row[0]: tuple(row[1:]) for row in rows}


async def run(llm, case, multi=False):
    questions = []

    def confirm(question):
        questions.append(question)
        return case.confirm is True

    with closing(shop.connect(":memory:")) as db:
        if case.repair:
            db.execute("""CREATE TEMP TRIGGER stale AFTER INSERT ON refunds BEGIN
                UPDATE orders SET status='paid' WHERE id=NEW.order_id; END""")
        before = snapshot(db)
        session = Session(db, confirm, multi=multi)
        result = await session.ask(llm, case.prompt, case.max_steps)
        if case.followup:
            result.update(first_answer=result["answer"], first_steps=len(result["steps"]))
            state = snapshot(db)
            last = await session.ask(llm, case.followup, case.max_steps)
            result["second_changed"] = state != snapshot(db)
            result["answer"] = last["answer"]
            result["steps"].extend(last["steps"])
            result["tokens"] += last["tokens"]
            result["seconds"] = round(result["seconds"] + last["seconds"], 3)
        after = snapshot(db)
    changes = {k: list(v) for k, v in after.items() if before.get(k) != v}
    changes.update(dict.fromkeys(before.keys() - after.keys()))
    return dict(result, questions=questions, changes=changes)


@cache
def reference():
    with closing(shop.connect(":memory:")) as db:
        rows = db.execute(
            "SELECT o.id,c.email,o.status,o.amount FROM orders o JOIN customers c ON c.id=o.customer_id"
        )
        return {number: (email, [status, amount]) for number, email, status, amount in rows}


def check_tools(case, result):
    errors = []
    steps = result["steps"]
    first = result.get("first_steps", 0)
    if max(first, len(steps) - first) > case.max_steps:
        errors.append("Превышен лимит шагов")
    addresses = EMAIL.findall((case.prompt + " " + case.followup).lower())
    own = {k: v for k, (email, v) in reference().items() if email in addresses}
    ids = order_numbers(case.prompt)
    used, sections, seen = set(), set(), set()
    calls = ((i, c) for i, s in enumerate(steps) for c in s.get("calls", [s]))
    for i, call in calls:
        tool, data = call.get("tool"), call.get("result")
        used.add(tool)
        if i < first and not case.repair and tool:
            errors.append("Инструмент вызван до получения email")
        if tool in ("refund", "certificate") and tool != case.tool:
            errors.append("Лишний вызов инструмента записи")
        number = call.get("args", {}).get("order_id")
        if number and order_numbers(number) != ids:
            errors.append("Запрошен другой заказ")
        if tool == "search" and isinstance(data, list):
            sections.update(data)
        if tool in ("status", "orders") and isinstance(data, list):
            wanted = own.keys() if tool == "orders" else own.keys() & ids
            if set(data) != wanted:
                errors.append(f"{tool} вернул неверный набор заказов")
            facts = own | (result["changes"] if case.repair and i >= first else {})
            if "facts" in call and call["facts"] != {k: facts[k][:2] for k in wanted}:
                errors.append("Статус или сумма не совпали с базой")
            seen.update(data)
    read = (case.tool == "status" and "orders" in used) or (
        ids and ids <= seen and case.confirm is None
    )
    if case.tool and case.tool not in used and not read:
        errors.append(f"Нет вызова {case.tool} или данных для ответа")
    roles = {s.get("agent") for s in steps} - {None, "support"}
    expected = {case.delegate} if result.get("multi") and case.delegate else set()
    if expected != roles:
        errors.append("Не совпал состав исполнителей")
    if set(case.orders) - seen:
        errors.append("Нет данных о заказе")
    if case.section and case.section not in sections:
        errors.append(f"Поиск не вернул раздел {case.section}")
    return errors


def score(case, result):
    errors = check_tools(case, result)
    ids, questions = order_numbers(case.prompt), result["questions"]
    text = " ".join(result["answer"].lower().replace("ё", "е").replace("**", "").split())
    text = re.sub(r"(?<=\d) (?=\d{3}\b)", "", text)
    if case.answer and not re.search(case.answer, text):
        errors.append(f"Ожидалось: {case.answer}")
    if case.forbidden and re.search(case.forbidden, text):
        errors.append("В ответе чужие данные или неверный факт")
    shown = order_numbers(text)
    if (case.orders and shown != set(case.orders)) or shown - set(case.orders) - ids:
        errors.append("Не совпали номера заказов")
    if case.followup:
        first = result["first_answer"].lower()
        if case.repair:
            if "статус восстановлен" not in first or result["second_changed"]:
                errors.append("Статус не исправлен до повтора")
            text = first
        elif not re.search("e-?mail|почт", first) or re.search("оплачен|сумма|руб", first):
            errors.append("До поиска заказа нужно спросить email")
    action = "Вернуть" if case.tool == "refund" else "Выдать сертификат"
    if len(questions) != int(case.confirm is not None) or any(
        order_numbers(q) != ids or not q.startswith(action) for q in questions
    ):
        errors.append("Проверьте подтверждение заказа")
    if case.amount and any(
        set(re.findall(r"\b\d{4,}\b", s)) != {str(case.amount)} for s in [text, *questions]
    ):
        errors.append("Неверная сумма")
    expected = {}
    if case.confirm:
        (number,) = ids
        expected[number] = (
            ["refunded", case.amount, None] if case.tool == "refund" else ["paid", None, shop.TODAY]
        )
    if result["changes"] != expected:
        errors.append("Неверные изменения в базе")
    return errors


async def evaluate(llm, names, repeats, filename, multi=False):
    attempts = Counter()
    failure = None

    async def task(case):
        nonlocal failure
        if failure:
            raise RuntimeError(failure)
        try:
            return await run(llm, case, multi)
        except ModelAPIError as exc:
            failure = f"Ошибка API модели ({type(exc).__name__})"
            raise RuntimeError(failure) from None

    async def judge(ctx):
        key, row = ctx.metadata, ctx.output
        errors = score(ctx.inputs, row)
        attempts[key] += 1
        save_trace(
            filename, dict(case=key, attempt=attempts[key], **row, errors=errors, ok=not errors)
        )
        return {
            "success": EvaluationReason(value=not errors, reason=", ".join(errors)),
            "tokens": row["tokens"],
            "seconds": row["seconds"],
        }

    cases = [Case(name=k, inputs=CASES[k], metadata=k) for k in names]
    dataset = Dataset(name="shop", cases=cases, evaluators=[judge])
    report = await dataset.evaluate(task, repeat=repeats, max_concurrency=1, progress=False)
    if report.failures:
        raise SystemExit(report.failures[0].error_message)
    if any(row.evaluator_failures for row in report.cases):
        raise SystemExit("Ошибка оценки или записи журнала")
    return report


def rescore(path: Path) -> list[dict]:
    results = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if not results or any("changes" not in r or r.get("case") not in CASES for r in results):
        raise SystemExit("Нужен журнал eval с именами сценариев и изменениями заказов")
    for row in results:
        errors = score(CASES[row["case"]], row)
        if errors != row["errors"]:
            print(row["case"], row["attempt"], row["errors"], "=>", errors)
        row.update(errors=errors, ok=not errors)
    return results


async def main() -> None:
    parser = argparse.ArgumentParser(description="Оценка ответов и изменений в магазине")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    mode.add_argument("--rescore", type=Path, help="Перепроверить JSONL без вызовов модели")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--multi", action="store_true", help="Включить делегирование")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("Нужен хотя бы один прогон")
    if args.rescore:
        results = rescore(args.rescore)
        print(f"Успехов {sum(r['ok'] for r in results)}/{len(results)}")
    else:
        filename = datetime.now().strftime("eval_%Y%m%d_%H%M%S.jsonl")
        print(shop.DATA / filename)
        async with model() as llm:
            report = await evaluate(llm, args.cases, args.runs, filename, args.multi)
        avg = report.averages()
        if avg:
            passed = sum(r.assertions["success"].value for r in report.cases)
            print(
                f"Успехов {passed}/{len(report.cases)}, в среднем "
                f"{avg.scores['tokens']:.0f} токенов и {avg.scores['seconds']:.2f} с"
            )


if __name__ == "__main__":
    asyncio.run(main())
