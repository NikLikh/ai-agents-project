# Поддержка магазина курсов

Агент отвечает по каталогу и правилам, ищет заказы, оформляет возвраты и выдаёт сертификаты. Дата магазина в задаче - 15 декабря 2026 года.

## Запуск

Нужны uv, Python 3.12+ с SQLite FTS5 и `OPENAI_API_KEY` в окружении. По умолчанию используется `gpt-6.2-sol`. Другую модель с инструментами Responses API можно задать в `LLM_MODEL`.

```sh
uv sync --locked
uv run agent.py
uv run agent.py --multi
```

> Мой email ivan.fedorov@example.com. Верни деньги за A-144.

На свежей базе чат попросит подтвердить возврат 8010 руб. После "да" деньги возвращаются один раз, даже если повторить запрос.

По умолчанию база лежит в `../04_data/shop.db`. Пустая папка в `DATA_DIR` даёт свежую базу из [shop.sql](shop.sql). Команды чата - `/new` и `/exit`. Сообщения отправляются в API, для примеров есть учебные email.

## Агент и база

SQLite FTS5 ищет до двух разделов в [правилах](rules.md) и [каталоге](courses.md). Заказы отбираются по email покупателя из чата. Возврат на сумму заказа со скидкой и выдачу сертификата покупатель подтверждает в консоли. Сумма и статус возврата проверяются до коммита транзакции.

В `--multi` агент `reader` читает найденные разделы, а `refund_check` сверяет сумму по [SKILL.md](SKILL.md) и полям заказа без email, номера и комментария. Расхождение блокирует возврат. Пять запросов к модели на реплику делятся между всеми агентами.

## Проверка

```sh
uv run pytest -q
uv run eval.py --multi --cases discount rag recover --runs 1
uv run eval.py
uv run eval.py --multi
```

Тесты идут без сети. Полный eval запускает 21 сценарий по три раза, каждый с новой базой в памяти. Путь к JSONL печатается при запуске. Готовый журнал проверяется без модели командой `uv run eval.py --rescore ПУТЬ_К_JSONL`. [Результаты](REPORT.md).

## Песочница

Из корня проекта на Linux с Bubblewrap, пользовательскими пространствами имён и системным Python 3.12+

```sh
uv sync --locked --python /usr/bin/python3
sh sandbox.sh
```

Скрипт запускает тесты с `FunctionModel` или переданные ему аргументы Python. Внутри доступна запись в `/tmp`, сеть и домашняя папка закрыты. [Проверка изоляции](REPORT.md#песочница).

<details>
<summary>Проверка изоляции</summary>

```sh
sh sandbox.sh - <<'PY'
import errno, os, socket, shop
from pathlib import Path
assert "OPENAI_API_KEY" not in os.environ
assert not Path("/app/.git").exists() and not Path("/home").exists()
for name in ("/app/agent.py", "/app/shop.sql", "/app/attempt"):
    try:
        open(name, "ab")
    except OSError as exc:
        assert exc.errno == errno.EROFS
    else:
        raise AssertionError(name)
with socket.socket() as s:
    assert s.connect_ex(("192.0.2.1", 443)) == errno.ENETUNREACH
shop.DATA.mkdir(exist_ok=True)
db = shop.connect(shop.DATA / "test.db")
print(db.execute("SELECT count(*) FROM orders").fetchone()[0])
PY
```

При успешной проверке выводится 120.

</details>
