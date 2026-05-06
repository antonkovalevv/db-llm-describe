# db-llm-describe

Универсальный скрипт, который подключается к PostgreSQL, выгружает схему БД
(`CREATE TABLE` + примеры строк) и просит LLM (через OpenRouter) написать
текстовое описание базы и нарисовать визуальную ER-схему в Mermaid.

## Структура

```
.
├── db_to_llm.py        # основной скрипт
├── requirements.txt
├── .env.example        # шаблон переменных окружения
└── out/                # сюда пишутся schema.txt / description.md / schema.mmd /
                        #   schema.png (отрисованная ER-диаграмма)
```

## Установка

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # и впиши свой OPENROUTER_API_KEY
```

## Запуск скрипта. 
Самый удобный вариант — интерактивный режим

   ```bash
   python db_to_llm.py -i
   ```

   Скрипт спросит host / port / user / password / dbname / sslmode
   (с дефолтными значениями) и всё сделает сам.

   Не интерактивно (классические флаги):

   ```bash
   python db_to_llm.py \
       --host localhost --port 5432 \
       --user postgres --password postgres \
       --dbname sales_demo \
       --outdir out
   ```

После выполнения в `out/` появятся:

   - `schema.txt` — реконструированные `CREATE TABLE` и сэмплы строк (JSON);
   - `description.md` — текстовое описание БД от LLM + блок `mermaid`;
   - `schema.mmd` — отдельный файл с ER-диаграммой Mermaid;
   - `schema.png` — **готовая отрисованная диаграмма** (через mermaid.ink).

   `.png` можно открыть напрямую и вставить в отчёт. Если нужен векторный
   формат — запускай с `--render svg` или `--render both`.

Все параметры можно задать флагами:

```bash
python db_to_llm.py \
    --host db.prod.example.com --port 5432 \
    --user readonly --password "$DB_PASSWORD" \
    --dbname analytics \
    --sslmode require \
    --schema public \
    --sample-rows 3 \
    --model openai/gpt-oss-120b:free \
    --render both \
    --outdir reports/analytics
```

Или через переменные окружения (`.env`): `DB_HOST`, `DB_PORT`, `DB_USER`,
`DB_PASSWORD`, `DB_NAME`, `DB_SCHEMA`, `DB_SSLMODE`, `OPENROUTER_API_KEY`,
`OPENROUTER_MODEL`.



## Полезные флаги

| флаг             | назначение                                                     |
|------------------|----------------------------------------------------------------|
| `-i, --interactive` | спросить параметры подключения в консоли (пароль скрыт)     |
| `--sslmode`      | `disable / prefer / require / verify-full` (нужен для облака)  |
| `--schema`       | ограничиться одной схемой (по умолчанию — все не системные)    |
| `--sample-rows`  | сколько строк брать из каждой таблицы (по умолчанию 5)         |
| `--render`       | `png` (по умолчанию) / `svg` / `both` / `none` — рендер ER-диаграммы |
| `--no-llm`       | только сделать `schema.txt`, не звать LLM                      |
| `--model`        | id модели OpenRouter, например `openai/gpt-4o-mini`            |

## Как это работает

1. `psycopg` подключается к Postgres.
2. Через `information_schema` + `pg_catalog` собираются:
   - таблицы и колонки (типы, длина, nullability, default);
   - первичные/уникальные ключи, внешние ключи, CHECK-ограничения;
   - индексы (без авто-индексов первичного ключа).
3. Для каждой таблицы берётся `LIMIT N` строк, значения сериализуются в JSON.
4. Всё это собирается в один текст и отправляется OpenRouter с системным
   промптом, который требует строгий формат ответа: сначала текстовое
   описание, потом блок `erDiagram` в Mermaid.
5. Из ответа извлекается Mermaid-блок, пишется в `schema.mmd` и **рендерится в
   PNG/SVG** через бесплатный сервис https://mermaid.ink (без локальной
   установки Node/mermaid-cli).