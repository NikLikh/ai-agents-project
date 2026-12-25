import os
import re
import sqlite3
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


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    if not db.execute("select 1 from sqlite_schema where type = 'table'").fetchone():
        db.executescript((ROOT / "shop.sql").read_text(encoding="utf-8"))
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("create virtual table temp.docs using fts5(file unindexed, title, body)")
    with db:
        db.executemany("insert into docs values (?, ?, ?)", sections())
    return db


def search(db, query):
    terms = re.findall(r"[^\W_]{3,}", query.lower())[:10]
    if not terms:
        return []
    pattern = " OR ".join(f'"{word[:5]}"*' for word in terms)
    sql = """select file, title, body from docs
             where docs match ? order by bm25(docs, 0, 5, 1) limit 2"""
    rows = db.execute(sql, (pattern,))
    return [dict(row) for row in rows]


def orders(db, email, order_id=""):
    sql = """
        select o.id, c.title, c.start_date, o.amount, o.status,
               o.created_at, o.progress_pct, s.created_at as certificate_date
        from orders o
        join customers u on u.id = o.customer_id
        join courses c on c.id = o.course_id
        left join certificates s on s.order_id = o.id
        where u.email = :email and (:id = '' or o.id = :id)
        order by o.id
    """
    return [dict(row) for row in db.execute(sql, {"email": email, "id": order_id})]


def refusal(order, action):
    if order["status"] == "cancelled":
        return "Заказ отменён."
    if order["status"] != "paid":
        return "Деньги уже возвращены."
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


def change(db, email, order, action, confirm):
    if action not in ("refund", "certificate"):
        raise ValueError("Неизвестная операция")
    if reason := refusal(order, action):
        return reason
    number, amount = order["id"], order["amount"]
    question = f"Вернуть {amount} руб." if action == "refund" else "Выдать сертификат"
    if not confirm(f"{question} по заказу {number}?"):
        return "Подтверждения нет. Заказ не изменён."

    # Между показом суммы и ответом "да" заказ мог измениться.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if orders(db, email, number) != [order]:
            return "Данные заказа изменились. Проверьте его заново."
        if action == "certificate":
            db.execute("insert into certificates(order_id, created_at) values (?, ?)", (number, TODAY))
            return f"Сертификат выдан {TODAY}."
        mark = "update orders set status = 'refunded' where id = ?"
        db.execute(mark, (number,))
        db.execute("""insert into refunds(order_id, amount, created_at, reason)
            values (?, ?, ?, 'По просьбе покупателя')""", (number, amount, TODAY))
        check = """select o.status, r.amount from orders o
                   join refunds r on r.order_id = o.id where o.id = ?"""
        receipt = db.execute(check, (number,)).fetchone()
        repaired = receipt is not None and tuple(receipt) == ("paid", amount)
        if repaired:
            db.execute(mark, (number,))
            receipt = db.execute(check, (number,)).fetchone()
        if not receipt or tuple(receipt) != ("refunded", amount):
            raise sqlite3.IntegrityError("Сумма или статус возврата не совпали с заказом")
    prefix = "Статус восстановлен. " if repaired else ""
    return prefix + f"Возврат оформлен на {amount} руб. Срок зачисления на карту - 5-10 рабочих дней."
