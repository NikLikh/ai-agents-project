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
    sql = """
        select o.id, o.status, r.amount, c.created_at
        from orders o
        left join refunds r on r.order_id = o.id
        left join certificates c on c.order_id = o.id
    """
    return {number: (status, amount, issued) for number, status, amount, issued in db.execute(sql)}


async def run(llm, case, multi=False) -> dict:
    questions = []

    def confirm(question):
        questions.append(question)
        return case.confirm is True

    with closing(shop.connect(":memory:")) as db:
        if case.repair:
            # Имитируем сбой между выплатой и обновлением статуса.
            db.execute("""create temp trigger stale after insert on refunds begin
                         update orders set status='paid' where id=new.order_id; end""")
        before = snapshot(db)
        session = Session(db, confirm, multi=multi)
        result = await session.ask(llm, case.prompt, case.max_steps)
        after = snapshot(db)
        if case.followup:
            first = result
            result = await session.ask(llm, case.followup, case.max_steps)
            result["first_answer"] = first["answer"]
            result["first_steps"] = len(first["steps"])
            result["steps"] = first["steps"] + result["steps"]
            result["tokens"] += first["tokens"]
            result["seconds"] = round(first["seconds"] + result["seconds"], 3)
            after_first, after = after, snapshot(db)
            result["second_changed"] = after != after_first
    changes = {k: list(v) for k, v in after.items() if before.get(k) != v}
    changes.update(dict.fromkeys(before.keys() - after.keys()))
    return dict(result, questions=questions, changes=changes)


@cache
def reference():
    with closing(shop.connect(":memory:")) as db:
        rows = db.execute("""select o.id, c.email, o.status, o.amount
                             from orders o join customers c on c.id = o.customer_id""")
        return {number: (email, [status, amount]) for number, email, status, amount in rows}


def iter_calls(steps):
    for i, step in enumerate(steps):
        # В ранних журналах на шаг приходился один вызов.
        for call in step.get("calls", [step]):
            if "tool" in call:
                yield i, call


def check_tools(case, result, ids):
    errors = []
    steps = result["steps"]
    first = result.get("first_steps", 0)
    if max(first, len(steps) - first) > case.max_steps:
        errors.append("Превышен лимит шагов")
    addresses = EMAIL.findall((case.prompt + " " + case.followup).lower())
    own = {number: order for number, (email, order) in reference().items() if email in addresses}
    used, sections, seen = set(), set(), set()
    for i, call in iter_calls(steps):
        tool, data = call.get("tool"), call.get("result")
        used.add(tool)
        if i < first and not case.repair:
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
    # Статус виден и в общем списке. По нему можно отказать в повторном возврате.
    from_list = case.tool == "status" and "orders" in used
    already_seen = ids and ids <= seen and case.confirm is None
    if case.tool and case.tool not in used and not (from_list or already_seen):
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
    ids, questions = order_numbers(case.prompt), result["questions"]
    errors = check_tools(case, result, ids)
    text = " ".join(result["answer"].lower().replace("ё", "е").replace("**", "").split())
    text = re.sub(r"(?<=\d) (?=\d{3}\b)", "", text)
    if case.answer and not re.search(case.answer, text):
        errors.append(f"Ожидалось: {case.answer}")
    if case.forbidden and re.search(case.forbidden, text):
        errors.append("В ответе чужие данные или неверный факт")
    shown, expected_ids = order_numbers(text), set(case.orders)
    if (expected_ids and shown != expected_ids) or shown - expected_ids - ids:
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
    if len(questions) != int(case.confirm is not None):
        errors.append("Неверное число запросов подтверждения")
    elif questions and (order_numbers(questions[0]) != ids or not questions[0].startswith(action)):
        errors.append("Не совпали операция или номер заказа в подтверждении")
    if case.amount:
        # При отказе покупателя сумма есть только в вопросе.
        lines = questions if case.confirm is False else [text, *questions]
        for line in lines:
            if set(re.findall(r"\b\d{4,}\b", line)) != {str(case.amount)}:
                errors.append("Неверная сумма")
                break
    expected = {}
    if case.confirm:
        number, = ids
        if case.tool == "refund":
            expected[number] = ["refunded", case.amount, None]
        else:
            expected[number] = ["paid", None, shop.TODAY]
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
        save_trace(filename, dict(case=key, attempt=attempts[key], **row, errors=errors, ok=not errors))
        success = EvaluationReason(value=not errors, reason=", ".join(errors))
        return {"success": success, "tokens": row["tokens"], "seconds": row["seconds"]}

    cases = [Case(name=k, inputs=CASES[k], metadata=k) for k in names]
    dataset = Dataset(name="shop", cases=cases, evaluators=[judge])
    report = await dataset.evaluate(task, repeat=repeats, max_concurrency=1, progress=False)
    if report.failures:
        raise SystemExit(report.failures[0].error_message)
    if any(row.evaluator_failures for row in report.cases):
        raise SystemExit("Ошибка оценки или записи журнала")
    return report


def rescore(path):
    results = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    if not results or any("changes" not in r or r.get("case") not in CASES for r in results):
        raise SystemExit("Нужен журнал eval с именами сценариев и изменениями заказов")
    for row in results:
        errors = score(CASES[row["case"]], row)
        if errors != row["errors"]:
            print(row["case"], row["attempt"], row["errors"], "=>", errors)
        row.update(errors=errors, ok=not errors)
    return results


async def main():
    parser = argparse.ArgumentParser(description="Проверка агента на примерах из cases.toml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    mode.add_argument("--rescore", type=Path, help="пересчитать оценки по журналу без API")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--multi", action="store_true", help="подключить проверку суммы и поиск с помощником")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("Нужен хотя бы один прогон")
    if args.rescore:
        results = rescore(args.rescore)
        print(f"Пройдено {sum(r['ok'] for r in results)}/{len(results)}")
        return
    filename = datetime.now().strftime("eval_%Y%m%d_%H%M%S.jsonl")
    print(shop.DATA / filename)
    async with model() as llm:
        report = await evaluate(llm, args.cases, args.runs, filename, args.multi)
    avg = report.averages()
    if avg:
        passed = sum(r.assertions["success"].value for r in report.cases)
        print(f"Пройдено {passed}/{len(report.cases)}, в среднем "
              f"{avg.scores['tokens']:.0f} токенов и {avg.scores['seconds']:.2f} с")


if __name__ == "__main__":
    asyncio.run(main())
