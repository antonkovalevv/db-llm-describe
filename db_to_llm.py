from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import re
import sys
import textwrap
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import requests
from dotenv import load_dotenv


# Описание структуры таблицы (заполняется по данным из БД)

@dataclass
class Column:
    name: str
    data_type: str
    is_nullable: bool
    default: str | None
    char_max_length: int | None
    numeric_precision: int | None
    numeric_scale: int | None

    def render_type(self) -> str:
        # Возвращает SQL-тип в каноническом виде: VARCHAR(200), NUMERIC(10,2)...
        t = self.data_type.lower()
        if t in {"character varying", "varchar"} and self.char_max_length:
            return f"VARCHAR({self.char_max_length})"
        if t in {"character", "char"} and self.char_max_length:
            return f"CHAR({self.char_max_length})"
        if t == "numeric" and self.numeric_precision is not None:
            if self.numeric_scale:
                return f"NUMERIC({self.numeric_precision}, {self.numeric_scale})"
            return f"NUMERIC({self.numeric_precision})"
        return self.data_type.upper()


@dataclass
class ForeignKey:
    columns: list[str]
    ref_table: str
    ref_columns: list[str]
    on_delete: str | None = None
    on_update: str | None = None


@dataclass
class Table:
    schema: str
    name: str
    columns: list[Column] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    unique_constraints: list[list[str]] = field(default_factory=list)
    check_constraints: list[str] = field(default_factory=list)
    indexes: list[str] = field(default_factory=list)
    sample_rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


# Чтение схемы БД через information_schema и pg_catalog

# Системные схемы Postgres — их пропускаем
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")


def fetch_tables(conn: psycopg.Connection, schema_filter: str | None) -> list[Table]:
    # Получаем список пользовательских таблиц
    where = ["table_type = 'BASE TABLE'"]
    params: list[Any] = []
    if schema_filter:
        where.append("table_schema = %s")
        params.append(schema_filter)
    else:
        where.append(f"table_schema NOT IN {SYSTEM_SCHEMAS}")

    sql = f"""
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE {' AND '.join(where)}
        ORDER BY table_schema, table_name
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return [Table(schema=row[0], name=row[1]) for row in cur.fetchall()]


def fetch_columns(conn: psycopg.Connection, table: Table) -> None:
    # Колонки таблицы: имя, тип, nullability, default, длина/точность
    sql = """
        SELECT
            column_name,
            data_type,
            is_nullable,
            column_default,
            character_maximum_length,
            numeric_precision,
            numeric_scale
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        ORDER BY ordinal_position
    """
    with conn.cursor() as cur:
        cur.execute(sql, (table.schema, table.name))
        for row in cur.fetchall():
            table.columns.append(
                Column(
                    name=row[0],
                    data_type=row[1],
                    is_nullable=(row[2] == "YES"),
                    default=row[3],
                    char_max_length=row[4],
                    numeric_precision=row[5],
                    numeric_scale=row[6],
                )
            )


def fetch_constraints(conn: psycopg.Connection, table: Table) -> None:
    # PRIMARY KEY и UNIQUE — могут быть составными, поэтому группируем по имени
    pk_sql = """
        SELECT tc.constraint_type, kcu.column_name, kcu.ordinal_position,
               tc.constraint_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema   = kcu.table_schema
        WHERE tc.table_schema = %s AND tc.table_name = %s
          AND tc.constraint_type IN ('PRIMARY KEY', 'UNIQUE')
        ORDER BY tc.constraint_name, kcu.ordinal_position
    """
    with conn.cursor() as cur:
        cur.execute(pk_sql, (table.schema, table.name))
        groups: dict[tuple[str, str], list[str]] = {}
        for ctype, col, _, cname in cur.fetchall():
            groups.setdefault((ctype, cname), []).append(col)
        for (ctype, _), cols in groups.items():
            if ctype == "PRIMARY KEY":
                table.primary_key = cols
            else:
                table.unique_constraints.append(cols)

    # FOREIGN KEY со ссылкой на целевую таблицу/колонки и правилами ON DELETE/UPDATE
    fk_sql = """
        SELECT
            kcu.column_name,
            ccu.table_schema  AS ref_schema,
            ccu.table_name    AS ref_table,
            ccu.column_name   AS ref_column,
            rc.delete_rule,
            rc.update_rule,
            tc.constraint_name,
            kcu.ordinal_position
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema   = kcu.table_schema
        JOIN information_schema.referential_constraints rc
          ON tc.constraint_name = rc.constraint_name
         AND tc.constraint_schema = rc.constraint_schema
        JOIN information_schema.constraint_column_usage ccu
          ON ccu.constraint_name = rc.unique_constraint_name
         AND ccu.constraint_schema = rc.unique_constraint_schema
        WHERE tc.table_schema = %s AND tc.table_name = %s
          AND tc.constraint_type = 'FOREIGN KEY'
        ORDER BY tc.constraint_name, kcu.ordinal_position
    """
    with conn.cursor() as cur:
        cur.execute(fk_sql, (table.schema, table.name))
        fks: dict[str, ForeignKey] = {}
        for col, ref_schema, ref_table, ref_col, on_del, on_upd, cname, _ in cur.fetchall():
            ref_qualified = (
                ref_table
                if ref_schema == table.schema
                else f"{ref_schema}.{ref_table}"
            )
            if cname not in fks:
                fks[cname] = ForeignKey(
                    columns=[col],
                    ref_table=ref_qualified,
                    ref_columns=[ref_col],
                    on_delete=on_del,
                    on_update=on_upd,
                )
            else:
                fks[cname].columns.append(col)
                fks[cname].ref_columns.append(ref_col)
        table.foreign_keys = list(fks.values())

    # CHECK — берём из pg_catalog, чтобы получить полное выражение
    chk_sql = """
        SELECT pg_get_constraintdef(con.oid)
        FROM pg_constraint con
        JOIN pg_class rel  ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = %s AND rel.relname = %s AND con.contype = 'c'
    """
    with conn.cursor() as cur:
        cur.execute(chk_sql, (table.schema, table.name))
        table.check_constraints = [row[0] for row in cur.fetchall()]


def fetch_indexes(conn: psycopg.Connection, table: Table) -> None:
    # Индексы. Авто-индексы первичного ключа (_pkey) пропускаем 
    # PRIMARY KEY уже выводится внутри CREATE TABLE.
    sql = """
        SELECT indexdef
        FROM pg_indexes
        WHERE schemaname = %s AND tablename = %s
        ORDER BY indexname
    """
    with conn.cursor() as cur:
        cur.execute(sql, (table.schema, table.name))
        for (defn,) in cur.fetchall():
            if "_pkey" in defn:
                continue
            table.indexes.append(defn)


def fetch_samples(conn: psycopg.Connection, table: Table, limit: int) -> None:
    # Берём количество строк и несколько строк для примера
    with conn.cursor() as cur:
        cur.execute(f'SELECT COUNT(*) FROM "{table.schema}"."{table.name}"')
        table.row_count = cur.fetchone()[0]

        cur.execute(
            f'SELECT * FROM "{table.schema}"."{table.name}" LIMIT %s', (limit,)
        )
        cols = [d.name for d in cur.description]
        for row in cur.fetchall():
            table.sample_rows.append(
                {col: _to_jsonable(val) for col, val in zip(cols, row)}
            )


def _to_jsonable(value: Any) -> Any:
    # json.dumps не умеет datetime/Decimal/UUID/bytes — приводим к строке
    import datetime
    import decimal
    import uuid

    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<binary {len(bytes(value))} bytes>"
    return value


# Сборка текста schema.txt (CREATE TABLE + JSON-сэмплы)

def render_create_table(table: Table) -> str:
    # Собираем SQL CREATE TABLE из объекта Table
    lines: list[str] = [f'CREATE TABLE "{table.schema}"."{table.name}" (']
    parts: list[str] = []

    # Колонки
    for col in table.columns:
        line = f'    "{col.name}" {col.render_type()}'
        if not col.is_nullable:
            line += " NOT NULL"
        if col.default is not None:
            line += f" DEFAULT {col.default}"
        parts.append(line)

    # Ограничения
    if table.primary_key:
        cols = ", ".join(f'"{c}"' for c in table.primary_key)
        parts.append(f"    PRIMARY KEY ({cols})")

    for cols in table.unique_constraints:
        joined = ", ".join(f'"{c}"' for c in cols)
        parts.append(f"    UNIQUE ({joined})")

    for fk in table.foreign_keys:
        cols = ", ".join(f'"{c}"' for c in fk.columns)
        ref_cols = ", ".join(f'"{c}"' for c in fk.ref_columns)
        ref = (
            f'"{fk.ref_table}"'
            if "." not in fk.ref_table
            else ".".join(f'"{p}"' for p in fk.ref_table.split("."))
        )
        line = f"    FOREIGN KEY ({cols}) REFERENCES {ref} ({ref_cols})"
        if fk.on_delete and fk.on_delete.upper() != "NO ACTION":
            line += f" ON DELETE {fk.on_delete}"
        if fk.on_update and fk.on_update.upper() != "NO ACTION":
            line += f" ON UPDATE {fk.on_update}"
        parts.append(line)

    for chk in table.check_constraints:
        parts.append(f"    {chk}")

    lines.append(",\n".join(parts))
    lines.append(");")

    # Индексы — отдельными CREATE INDEX после таблицы
    for idx in table.indexes:
        lines.append(idx + ";")
    return "\n".join(lines)


def render_samples(table: Table, max_rows: int) -> str:
    if not table.sample_rows:
        return f"-- {table.qualified}: 0 rows"
    head = (
        f"-- {table.qualified}: showing {len(table.sample_rows)} of "
        f"{table.row_count} rows"
    )
    body = json.dumps(table.sample_rows[:max_rows], ensure_ascii=False, indent=2)
    return f"{head}\n{body}"


def build_schema_text(tables: list[Table], sample_rows: int) -> str:
    # Финальный текст: сначала все CREATE TABLE, затем сэмплы строк в JSON
    parts: list[str] = [
        "-- Схема БД (CREATE TABLE) + примеры строк",
        "",
    ]
    for t in tables:
        parts.append(render_create_table(t))
        parts.append("")
    parts.append("-- Примеры данных (JSON)")
    parts.append("")
    for t in tables:
        parts.append(render_samples(t, sample_rows))
        parts.append("")
    return "\n".join(parts)


# Запрос к LLM через OpenRouter

# Системный промпт: задаём строгий формат ответа,
# чтобы потом достать Mermaid-блок регуляркой
SYSTEM_PROMPT = """You are a senior data engineer. The user will give you the
schema of a PostgreSQL database (CREATE TABLE statements) together with a small
JSON sample of rows from each table. Your job:

1. Produce a clear, structured description of the database in Russian:
   - overall purpose of the DB,
   - table-by-table overview: what each table stores, key columns, relationships,
   - notable constraints / business rules,
   - 2-3 example analytical questions that this schema can answer.

2. Then draw a Mermaid `erDiagram` showing all tables and their relationships.
   Wrap it in a fenced code block with the language `mermaid`.

Output format (strict):

# Описание базы данных
<your textual description>

# Визуальная схема (Mermaid)
```mermaid
erDiagram
    ...
```
"""


def call_openrouter(
    schema_text: str,
    api_key: str,
    model: str,
    timeout: int = 120,
) -> str:
    # POST на /chat/completions, ответ — текст ассистента
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/devin-ai/db-llm-describe",
        "X-Title": "db-llm-describe",
    }
    payload = {
        "model": model,
        "temperature": 0.2, 
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Here is the schema and sample data of the database. "
                    "Please follow the format from the system prompt.\n\n"
                    f"{schema_text}"
                ),
            },
        ],
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise RuntimeError(
            f"OpenRouter API error {resp.status_code}: {resp.text[:500]}"
        )
    data = resp.json()
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError) as exc:
        raise RuntimeError(f"Unexpected OpenRouter response: {data}") from exc


# Регулярка достаёт текст между ```mermaid и ```
_MERMAID_BLOCK_RE = re.compile(r"```mermaid\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_mermaid(text: str) -> str | None:
    m = _MERMAID_BLOCK_RE.search(text)
    return m.group(1).strip() if m else None


# Рендер Mermaid в PNG/SVG через бесплатный сервис mermaid.ink

def _encode_mermaid_for_ink(mermaid_src: str) -> str:
    # mermaid.ink ждёт исходник в URL-safe base64
    data = mermaid_src.encode("utf-8")
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def render_mermaid(
    mermaid_src: str,
    fmt: str,
    timeout: int = 60,
    retries: int = 3,
) -> bytes:
    # GET https://mermaid.ink/img/<base64> для PNG, /svg/ для SVG.
    # Сервис иногда отдаёт 5xx — делаем retry с backoff.
    if fmt not in ("png", "svg"):
        raise ValueError(f"unsupported format: {fmt}")
    encoded = _encode_mermaid_for_ink(mermaid_src)
    endpoint = "img" if fmt == "png" else "svg"
    url = f"https://mermaid.ink/{endpoint}/{encoded}"

    last_err: str = ""
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, timeout=timeout)
            if resp.status_code == 200:
                return resp.content
            last_err = f"{resp.status_code}: {resp.text[:200]}"
        except requests.RequestException as exc:
            last_err = str(exc)
        if attempt < retries:
            time.sleep(2 * attempt)
    raise RuntimeError(f"mermaid.ink failed after {retries} attempts: {last_err}")


# Разбор аргументов командной строки и интерактивный ввов

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=textwrap.dedent(__doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Параметры подключения. Дефолты берутся из переменных окружения / .env
    p.add_argument("--host", default=os.getenv("DB_HOST"))
    p.add_argument("--port", type=int, default=int(os.getenv("DB_PORT", "5432")))
    p.add_argument("--user", default=os.getenv("DB_USER"))
    p.add_argument("--password", default=os.getenv("DB_PASSWORD"))
    p.add_argument("--dbname", default=os.getenv("DB_NAME"))
    p.add_argument(
        "--sslmode",
        default=os.getenv("DB_SSLMODE"),
        choices=[None, "disable", "allow", "prefer", "require", "verify-ca", "verify-full"],
        help="libpq sslmode. Use 'require' for Neon/Supabase/managed Postgres.",
    )
    p.add_argument("--schema", default=os.getenv("DB_SCHEMA"))
    p.add_argument("--sample-rows", type=int, default=5)
    p.add_argument("--outdir", default="out")
    p.add_argument(
        "--model",
        default=os.getenv("OPENROUTER_MODEL", "openai/gpt-oss-120b:free"),
    )
    p.add_argument(
        "--render",
        default="png",
        choices=["png", "svg", "both", "none"],
    )
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("-i", "--interactive", action="store_true")
    return p.parse_args()


def _prompt(label: str, default: str | None = None, *, secret: bool = False) -> str:
    # Чтение из stdin. Для пароля используем getpass 
    if secret:
        prompt = f"{label}: "
        try:
            value = getpass.getpass(prompt)
        except (EOFError, OSError):
            # Если терминала нет — fallback на обычный input
            print("(warning: no tty, password input will be visible)")
            value = input(prompt)
        return value or (default or "")
    suffix = f" [{default}]" if default else ""
    raw = input(f"{label}{suffix}: ").strip()
    return raw or (default or "")


def _fill_connection_params(args: argparse.Namespace) -> None:
    # Если каких-то параметров нет — спрашиваем у пользователя
    needs_prompt = args.interactive or not (args.host and args.user and args.dbname)
    if not needs_prompt:
        if args.password is None:
            args.password = ""
        return
    # В неинтерактивном режиме без TTY не спрашиваем (чтобы не зависнуть в CI)
    if not args.interactive and not sys.stdin.isatty():
        if args.password is None:
            args.password = ""
        return

    print("=== PostgreSQL connection ===")
    args.host = _prompt("Host", args.host or "localhost")
    port_str = _prompt("Port", str(args.port or 5432))
    try:
        args.port = int(port_str)
    except ValueError:
        print(f"Invalid port {port_str!r}, using 5432.")
        args.port = 5432
    args.user = _prompt("User", args.user or "postgres")
    args.password = _prompt("Password", args.password or "", secret=True)
    args.dbname = _prompt("Database", args.dbname or "postgres")
    if args.sslmode is None:
        # Для облачных провайдеров автоматически предлагаем require
        ssl_default = "require" if ".neon.tech" in (args.host or "") or "supabase" in (args.host or "") else "prefer"
        args.sslmode = _prompt(
            "SSL mode (disable/prefer/require/verify-full)", ssl_default
        ) or None
    print()


# Основной сценарий: 5 шагов конвейера

def main() -> int:
    load_dotenv()
    args = parse_args()
    _fill_connection_params(args)

    if not (args.host and args.user and args.dbname):
        print(
            "ERROR: missing connection params. "
            "Pass --host/--user/--dbname or run with --interactive.",
            file=sys.stderr,
        )
        return 2

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    # 1. Подключение к Postgres
    print(f"[1/5] Connecting to PostgreSQL {args.user}@{args.host}:{args.port}/{args.dbname}")
    conn_kwargs: dict[str, Any] = dict(
        host=args.host,
        port=args.port,
        user=args.user,
        password=args.password or "",
        dbname=args.dbname,
        connect_timeout=10,
    )
    if args.sslmode:
        conn_kwargs["sslmode"] = args.sslmode

    with psycopg.connect(**conn_kwargs) as conn:
        # 2. Чтение схемы и сэмплов
        print("[2/5] Reading schema...")
        tables = fetch_tables(conn, args.schema)
        if not tables:
            print(
                "ERROR: no user tables found. Use --schema to point to the right one.",
                file=sys.stderr,
            )
            return 2
        for t in tables:
            fetch_columns(conn, t)
            fetch_constraints(conn, t)
            fetch_indexes(conn, t)
            fetch_samples(conn, t, args.sample_rows)
            print(f"   - {t.qualified}  ({len(t.columns)} cols, {t.row_count} rows)")

    # 3. Сохраняем schema.txt
    schema_text = build_schema_text(tables, args.sample_rows)
    schema_path = outdir / "schema.txt"
    schema_path.write_text(schema_text, encoding="utf-8")
    print(f"[3/5] Wrote {schema_path}  ({schema_path.stat().st_size} bytes)")

    if args.no_llm:
        print("[4/5] --no-llm passed, skipping OpenRouter call.")
        return 0

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        print(
            "ERROR: OPENROUTER_API_KEY is not set. "
            "Pass --no-llm to skip the LLM step.",
            file=sys.stderr,
        )
        return 3

    # 4. Запрос к LLM, сохранение описания и Mermaid-исходника
    print(f"[4/5] Calling OpenRouter ({args.model}) ...")
    answer = call_openrouter(schema_text, api_key=api_key, model=args.model)

    desc_path = outdir / "description.md"
    desc_path.write_text(answer, encoding="utf-8")
    print(f"   - wrote {desc_path}")

    mermaid = extract_mermaid(answer)
    if not mermaid:
        print("   - WARNING: no ```mermaid block found in the LLM response.")
        print("[5/5] Skipping diagram render.")
        return 0

    mmd_path = outdir / "schema.mmd"
    mmd_path.write_text(mermaid + "\n", encoding="utf-8")
    print(f"   - wrote {mmd_path}")

    # 5. Рендер диаграммы в PNG/SVG
    if args.render == "none":
        print("[5/5] --render=none, skipping image render.")
        return 0

    formats = ["png", "svg"] if args.render == "both" else [args.render]
    print(f"[5/5] Rendering diagram via mermaid.ink ({', '.join(formats)})...")
    for fmt in formats:
        try:
            blob = render_mermaid(mermaid, fmt)
        except Exception as exc:  # noqa: BLE001
            print(f"   - WARNING: failed to render {fmt}: {exc}", file=sys.stderr)
            continue
        out_path = outdir / f"schema.{fmt}"
        out_path.write_bytes(blob)
        print(f"   - wrote {out_path} ({len(blob)} bytes)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
