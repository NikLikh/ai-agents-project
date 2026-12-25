import os
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("DATA_DIR", ROOT.parent / "04_data"))
TODAY = "2026-12-15"


def sections():
    for file in ("rules.md", "courses.md"):
        text = (ROOT / file).read_text(encoding="utf-8")
        for section in text.removeprefix("# ").split("\n## "):
            title, _, body = section.partition("\n")
            yield file, title, body.strip()


def connect(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table'").fetchone():
        db.executescript((ROOT / "shop.sql").read_text(encoding="utf-8"))
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("CREATE VIRTUAL TABLE temp.docs USING fts5(file UNINDEXED, title, body)")
    with db:
        db.executemany("INSERT INTO docs VALUES (?, ?, ?)", sections())
    return db


def search(db: sqlite3.Connection, query: str) -> list[dict]:
    # "Запись" и "записи" совпадают по первым пяти буквам.
    terms = re.findall(r"[^\W_]{3,}", query.lower())[:10]
    if not terms:
        return []
    pattern = " OR ".join(f'"{word[:5]}"*' for word in terms)
    rows = db.execute(
        """SELECT file, title, body FROM docs WHERE docs MATCH ?
           ORDER BY bm25(docs, 0, 5, 1) LIMIT 2""",
        (pattern,),
    )
    return [dict(row) for row in rows]


def orders(db: sqlite3.Connection, email: str, order_id: str = "") -> list[dict]:
    # Комментарий покупателя не нужен ни для одной операции.
    rows = db.execute(
        """SELECT o.id, c.title, c.start_date, o.amount, o.status, o.created_at,
                  o.progress_pct, s.created_at AS certificate_date
           FROM orders o JOIN customers u ON u.id = o.customer_id
           JOIN courses c ON c.id = o.course_id
           LEFT JOIN certificates s ON s.order_id = o.id
           WHERE u.email = ? AND (? = '' OR o.id = ?) ORDER BY o.id""",
        (email, order_id, order_id),
    )
    return [dict(row) for row in rows]


def refusal(order: dict, action: str) -> str:
    if order["status"] != "paid":
        return "Заказ отменён." if order["status"] == "cancelled" else "Деньги уже возвращены."
    if action == "certificate":
        if order["certificate_date"]:
            return f"Сертификат уже выдан {order['certificate_date']}."
        return "Пройдено меньше 80% курса." if order["progress_pct"] < 80 else ""
    if order["start_date"] > TODAY:
        return ""
    if order["created_at"] < "2026-12-01":
        return "Возврат недоступен. Курс начался, заказ оплачен до 1 декабря."
    if order["progress_pct"] >= 30:
        return "Возврат недоступен. Курс начался, пройдено 30% или больше."
    return ""


def change(
    db: sqlite3.Connection, email: str, order: dict, action: str, confirm: Callable[[str], bool]
) -> str:
    if action not in ("refund", "certificate"):
        raise ValueError("Неизвестная операция")
    if reason := refusal(order, action):
        return reason
    number, amount = order["id"], order["amount"]
    question = f"Вернуть {amount} руб." if action == "refund" else "Выдать сертификат"
    if not confirm(f"{question} по заказу {number}?"):
        return "Подтверждения нет. Заказ не изменён."

    # Не держим блокировку, пока человек отвечает.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if orders(db, email, number) != [order]:
            return "Данные заказа изменились. Проверьте его заново."
        if action == "certificate":
            db.execute(
                "INSERT INTO certificates(order_id, created_at) VALUES (?, ?)", (number, TODAY)
            )
            return f"Сертификат выдан {TODAY}."
        mark = "UPDATE orders SET status = 'refunded' WHERE id = ?"
        db.execute(mark, (number,))
        db.execute(
            """INSERT INTO refunds(order_id, amount, created_at, reason)
               VALUES (?, ?, ?, 'По просьбе покупателя')""",
            (number, amount, TODAY),
        )
        check = """SELECT o.status, r.amount FROM orders o
                   JOIN refunds r ON r.order_id=o.id WHERE o.id=?"""
        receipt = db.execute(check, (number,)).fetchone()
        repaired = receipt and receipt[0] == "paid" and receipt[1] == amount
        if repaired:
            # Выплата уже есть. Повторять можно только изменение статуса.
            db.execute(mark, (number,))
            receipt = db.execute(check, (number,)).fetchone()
        if not receipt or tuple(receipt) != ("refunded", amount):
            raise sqlite3.IntegrityError("Сумма или статус возврата не совпали с заказом")
    prefix = "Статус восстановлен. " if repaired else ""
    return (
        prefix + f"Возврат оформлен на {amount} руб. Срок зачисления на карту - 5-10 рабочих дней."
    )
