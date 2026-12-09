# jobwatch

Собирает вакансии из нескольких источников, оценивает по ключевым словам, кладёт в RabbitMQ.
Telegram-бот выдаёт **по одной** (лучшие первыми), пока не нажмёшь ✅ / ❌ — следующая не придёт.

```
habr / remoteok / hh / telegram-каналы   (collector, каждые 15 мин)
        │  score по config.yaml; дубли режет SQLite (source, ext_id)
        ▼
  score ≥ threshold ──► RabbitMQ "vacancies" (priority = score, prefetch=1) ──► bot ──► ты ✅/❌
  score <  threshold ─► SQLite status=skipped (не теряется: /skipped, /promote)
```

Всё состояние — `data/jobwatch.db` (SQLite): статус, оценка, когда решил. История не живёт в чате.

## Запуск (сервер)

```bash
cp .env.example .env        # TELEGRAM_BOT_TOKEN, OWNER_CHAT_ID, RABBITMQ_PASS
docker compose up -d --build
docker compose logs -f collector bot
```

Habr и RemoteOK работают сразу. Остальное включается по мере готовности:

- **hh.ru** — зарегистрируй app на dev.hh.ru, впиши `HH_CLIENT_ID/SECRET` в `.env` (анонимный API отдаёт 403).
  Код написан по документации, вживую не проверялся.
- **Telegram-каналы** — `TG_API_ID/HASH` с my.telegram.org, каналы в `telegram_channels` в `config.yaml`, один раз:
  `docker compose run --rm -it collector python -m jobwatch.sources.telegram` (код из SMS). Лучше отдельный аккаунт.
  Свои подписки (публичные каналы и группы) покажет `... jobwatch.sources.telegram channels` — выбери оттуда.
  Вживую не проверялся.

RabbitMQ UI: `ssh -L 16000:localhost:16000 server` → http://localhost:16000 (user `jobwatch`).

## База локально (DBeaver)

`./pull-db.sh` — снимок серверной базы в `data/jobwatch_snapshot.db` (SQLite backup API: живая база в WAL,
простой scp может потерять последние записи). Открыть в DBeaver как SQLite, только чтение; решения — через бота.

```sql
SELECT title, company, source, url, score, decided_at FROM vacancies
WHERE status = 'yes' ORDER BY decided_at DESC;
```

## Команды бота

`/stats` · `/liked` — последние ✅ · `/skipped` — отсеянные, лучшие сверху · `/promote <id>` — вернуть отсеянную в очередь

## Автоотклик в одно нажатие

```
✅ в боте ──► letters.py: письмо (сильные слоты llm.strong) ──► черновик в чате [📤 Отправить] [✏️ Изменить] [🚫 Пропустить]
                 профиль: profile.md + facts.md, голос: voice.md            │ только по нажатию
                                                                            ▼
            контакт в посте: @username / t.me → ЛС с твоего аккаунта (≤ apply.daily_tg_cap в день, в send_window)
                             email            → SMTP + CV_PATH во вложении (в send_window)
                             иначе (hh, Djinni, ATS) → бот даёт ссылку + текст, отправляешь сам
            через apply.followup_days раб. дней без follow-up → черновик follow-up с теми же кнопками
```

- Письмо: деталь их вакансии → твоя история с цифрой → один вопрос, ≤ 600 знаков, язык вакансии. Проверка: длина,
  стоп-слова (скилл human-cv-writing), есть цифра, в конце «?». Не прошло за 3 попытки → `needs_edit`, пишешь сам.
- **Изменить** — ответь на сообщение с письмом своим текстом (reply). Черновик обновится и придёт заново.
- Факты модель берёт **только** из `profile.md` и `facts.md`. Дополняй `facts.md` из Evidence Bank; `voice.md` —
  карточка голоса (инструкция внутри). Оба лежат рядом с `config.yaml`, правка применяется к следующему письму.
- Лог — таблица `applications` (status: draft / needs_edit / queued / sent / manual / skipped, variant, sent_at, followup_at).
  Счётчики — в `/stats`.
- Нужно в `.env` (значения — свои): `TG_API_ID`, `TG_API_HASH` (+ залогиненная сессия, см. выше) для ЛС;
  `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `CV_PATH` для email и ЛС. Можно шаблон с `{cv}` (Backend/AIML/Go/Generalist — выбирает скорер) и `{lang}` (en/ru): `/data/cv/Yerkebulan_Akbay_{cv}_CV_{lang}.pdf`; нет нужного файла → английский, затем Generalist.
  Не настроен отправитель → письмо этого канала отдаётся «вручную». Нет ключей сильных слотов → черновик пустой, пишешь сам.

## Как не потерять нужное

Ключевые слова **не вырезают**, а начисляют баллы (в заголовке ×2, минусы понижают). Ниже порога вакансия лежит
в базе. Если в `/skipped` видишь нужную — подними вес слова или опусти `threshold` в `config.yaml` (подхватится
в следующем цикле), а саму вакансию верни `/promote`.

## Разработка

```bash
uv sync && uv run pytest
```

## Не сделано (осознанно)

- Описание Habr тянется только для новых вакансий с баллом ≥ threshold/2 по заголовку и навыкам; остальные оцениваются без описания.
- Оценка через LLM вместо слов — точка расширения в `collect.run_once` (там, где вызывается `score`).
- MCP/доступ с локального Claude к `data/jobwatch.db` — отдельным шагом.
- Telegram-курсор двигается до записи в базу: падение ровно между ними теряет пачку постов.
