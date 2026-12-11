# RuLeaks.ArchiveBox — архитектура

Форк [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox) 0.9.77 (MIT), который служит **сервисом захвата
веб-страниц** для разделов «Соцсети» и «Ссылки» досье RuLeaks.dsStalker (`D:\JSProjs\RuLeaksFoottracker`).
Решения ниже приняты после разбора upstream (ArchiveBox + `abx-dl` + `abx-plugins`); при изменении решения этот
файл обновляется вместе с кодом.

## 1. Роли

| Кто | Отвечает за | Не делает |
|---|---|---|
| **ArchiveBox** (этот репозиторий) | принять URL, снять страницу набором плагинов, отдать статус по каждому плагину и путь к папке снимка | не знает пользователей dsStalker, досье, права, Google; не хранит архивы долго |
| **dsStalker** (`apps/server`) | очередь задач архивации, права (`authz.ts`), чтение готовых файлов, sha256, загрузка на Google Диск пользователя, запись в досье, удаление снимка из ArchiveBox | не запускает браузер и загрузчики сам |
| **Google Диск пользователя** | долговременное хранение файлов архива | — |

ArchiveBox — по сути «обработчик заданий» с REST API. Его пользователи, UI, публичный индекс, поиск и расписания
не используются. Всё, что пользователь видит, показывает dsStalker.

## 2. Схема

```
                        LXC-контейнер (без Docker)
 ┌───────────────────────────────────────────────────────────────────────────┐
 │  nginx ──► dsStalker (Node, user foottracker, 127.0.0.1:<port>)           │
 │                │  REST, X-ArchiveBox-API-Key                              │
 │                ▼                                                          │
 │  ArchiveBox (Python 3.13, user archivebox, 127.0.0.1:5797)                │
 │     uvicorn (API) + runner ──► хуки плагинов ──► Chrome (WACZ, PDF)       │
 │                │                         │                                │
 │                │ данные снимков: /srv/archivebox/data/archive/…           │
 │                │   (группа archivebox-read: dsStalker читает файлы)       │
 │                └──► PostgreSQL (127.0.0.1:5432, своя база и роль, §7)     │
 └──────────────────────────────────────────┼────────────────────────────────┘
                                            │ только публичный интернет
                                            ▼   (nftables, §6)
                                         сайты-цели
                                          
 dsStalker ──► Google Drive API (OAuth пользователя, scope drive.file) ──► папка пользователя
```

## 3. Поток захвата

1. Пользователь в досье нажимает «Архивировать» у ссылки (или «Обновить архив»). dsStalker проверяет право на
   редактирование досье и наличие у пользователя привязанного Google Диска и выбранной папки (§7).
2. dsStalker ставит задачу в свою очередь (одна активная на пользователя, ограничение на процесс — как у
   `pages/jobs.ts`) и вызывает `POST /api/v1/cli/add`:
   `{ "urls": [url], "depth": 0, "plugins": "<allowlist §5>", "only_new": false,
   "persona": "Default", "snapshot_max_size": …, "crawl_timeout": … }`. `plugins` — **строка через запятую**,
   не массив; пустая строка значит «все включённые» — не отправлять. `only_new=false` обязательно (по умолчанию
   upstream пропускает URL, уже бывший в любом crawl). `tag` не передаётся.
   Ответ содержит `crawl_id`; `snapshot_ids` почти всегда пуст — снимки создаёт runner позже.
3. dsStalker опрашивает `GET /api/v1/core/snapshots?crawl_id=…` /
   `GET /api/v1/core/snapshot/{id}?with_archiveresults=true`: `status`, `archiveresults[]` (статус каждого
   плагина), `output_dir`, `output_size`. Позже опрос можно заменить вебхуками (`django-signal-webhooks` уже есть).
4. По завершении dsStalker читает файлы прямо с диска из **`output_dir`** — абсолютный путь папки снимка
   (`/srv/archivebox/data/archive/users/<user>/snapshots/<дата>/<домен>/<uuid hex>`; поле добавлено форком).
   `archive_path` — путь URL веб-интерфейса, а не путь на диске. Чтение — общий LXC, группа на чтение, не через HTTP.
   dsStalker считает sha256 каждого файла, загружает выбранные файлы на Диск пользователя (resumable upload), пишет
   в досье запись архива (§8) и удаляет **crawl целиком**: `DELETE /api/v1/crawls/crawl/{crawl_id}` (снимки, папка
   crawl с логами, строки БД). `DELETE core/snapshot/{id}` удаляет
   только снимок (асинхронно, статус `deleting`) и оставляет строку Crawl с URL цели и папку crawl с логами.
   Страховка на случай сбоя — `DELETE_AFTER=1d` (deploy/archivebox.env.example).
5. Ошибка любого плагина — не ошибка задачи: архив сохраняется с тем, что получилось, а статус по плагинам
   показывается пользователю («скриншот — есть, PDF — нет: таймаут»).

Снимок в ArchiveBox живёт минуты–часы. Сервер не накапливает чужие данные; при сбое загрузки на Диск снимок
остаётся до повтора и удаляется по сроку (уборка на стороне dsStalker).

## 4. Используемый REST API

Базовый путь `/api/v1/`, авторизация заголовком `X-ArchiveBox-API-Key` (или `Authorization: Bearer`). Один
служебный токен на dsStalker, хранится в его `config.ini`.

| Вызов | Зачем |
|---|---|
| `POST cli/add` | поставить URL на захват (`AddCommandSchema`: `urls`, `plugins`, `depth`, `persona`, `snapshot_max_size`, `crawl_timeout`, `only_new`); запрещённый плагин в `plugins` → 422 |
| `GET core/snapshots`, `GET core/snapshot/{id}` | статус, результаты плагинов, `output_dir` (путь на диске), размеры |
| `GET core/archiveresults` | подробности по плагинам (ошибки, выходные файлы) |
| `DELETE crawls/crawl/{id}` | удалить crawl (снимки, файлы, логи) после загрузки на Диск |

Токен — только заголовком: upstream принимает и `?api_key=`, но ключ в URL попадает в логи. API требует токен
суперпользователя.

Остальное (админка `/admin/`, публичные страницы, `cli/schedule`, `search`, экспорт тегов) не используется.
Без авторизации upstream отдаёт: `auth/get_api_token` (логин+пароль → токен, перебор с loopback),
`auth/check_api_token`, `crawls/crawl/{id}/files/*` и `core/snapshot/{id}/screencast.jpg` (по правам crawl/снимка),
`core/tags/autocomplete/` (при `PUBLIC_INDEX`), а также веб-страницы снимков `/archive/…`, `/snapshot/…`,
`/public/` при `PERMISSIONS=public` / `PUBLIC_INDEX=True` — это **значения upstream по умолчанию**, поэтому в
`archivebox.env` они переопределены (§5). Сервис слушает только `127.0.0.1`, nginx его **не проксирует**, а Chrome
не может к нему обратиться (§6).

### 4.1. Контракт для dsStalker

Клиента в dsStalker ещё нет; это договорённость, по которой он пишется. Изменение схем ниже ломает dsStalker —
менять только обратно совместимо или в обоих проектах сразу.

**Общее.** База `http://127.0.0.1:5797/api/v1/`, заголовок `X-ArchiveBox-API-Key: <token>` (или
`Authorization: Bearer <token>`); `?api_key=` не использовать. Токен — суперпользователя, один на dsStalker, в его
`config.ini`. Ошибки: 401 — токен; 404 — нет объекта (`{"succeeded": false, "message": …}`); 422 — запрос не прошёл
проверку (`{"detail": …}`); 503 — прочие ошибки сервера (тот же формат, что у 404).

**1. Поставить захват** — `POST cli/add`, JSON:

```json
{
  "urls": ["https://example.com/page"],
  "plugins": "chrome,archivewebpage,pdf,pdfcompress,title,favicon,headers,redirects,modalcloser,istilldontcareaboutcookies,ublock,infiniscroll",
  "depth": 0,
  "parser": "url_list",
  "only_new": false,
  "persona": "Default",
  "snapshot_max_size": 0,
  "crawl_timeout": 0,
  "channel": "bg-sofia"
}
```

- `plugins` — строка через запятую, подмножество `RULEAKS_API_ALLOWED_PLUGINS` (§5): только WACZ — без `pdf` и
  `pdfcompress`, только PDF — без `archivewebpage`. `pdfcompress` сам подтягивает `pdf` и `chrome` (свои
  `required_plugins`). Другой плагин или пустая строка → 422 с перечнем разрешённых.
- `only_new=false` обязательно, иначе повторный архив того же URL не снимется. `snapshot_max_size` (байт) и
  `crawl_timeout` (сек), `0` — без лимита; соблюдение — открытый вопрос §10.
- `tag` не передавать: снимок ищется только по `crawl_id`, на сервере не остаётся строк тегов.
- `channel` — канал выхода (§6, «Каналы выхода»), имя из `GET ruleaks/channels`; не передан — `RULEAKS_DEFAULT_CHANNEL`.
  Неизвестное имя, канал без каналов на сервере или каналы без канала по умолчанию и без `channel` → 422; реестр с
  ошибкой → 503. Без `RULEAKS_CHANNELS` и без `channel` — как раньше.
- Ответ 200: `{"success": true, "errors": [], "result": {"crawl_id": "<uuid>", "num_snapshots": 0, "snapshot_ids": [],
  "queued_urls": [...]}, ...}`. **`crawl_id` сохранить сразу** — по нему опрос и удаление. `snapshot_ids` обычно
  пуст: снимок создаёт runner позже.

**2. Дождаться** — `GET core/snapshots?crawl_id=<crawl_id>&with_archiveresults=true`,
ответ `{"count": N, "items": [Snapshot], …}` (страница до 200, `limit`/`offset`); при `depth=0` снимок один. Пока `items` пуст — crawl ещё не начат.
Поля `Snapshot`, которые читает dsStalker:

| Поле | Значение |
|---|---|
| `id`, `crawl_id`, `url`, `title` | идентификаторы, итоговый заголовок страницы |
| `status` | `queued` → `started` → `sealed` (готово); `paused`; `deleting` — удаляется |
| `output_dir` | **абсолютный путь папки снимка на диске** (поле форка) |
| `archive_path` | путь URL веб-интерфейса — **не путь на диске**, не использовать |
| `output_size` | суммарный размер, байт |
| `archiveresults[]` | по результату на хук: `plugin`, `hook_name`, `status`, `output_str` (текст ошибки), `output_files` (`{"<относительный путь>": {"size", "mimetype", "extension", …}}`), `output_size`, `start_ts`, `end_ts` |

Статус результата: `succeeded`, `failed`, `skipped`, `noresults` — конечные; `queued`, `started`, `backoff`
(повтор), `paused` — нет. Готово, когда `status == "sealed"`. Ошибка плагина — не ошибка задачи (§3, п. 5):
пользователю показывается статус по каждому плагину. Интервал опроса — секунды; общий срок ожидания dsStalker
задаёт сам и по его истечении удаляет crawl (п. 4).

**3. Забрать файлы** — с диска, не по HTTP. Путь файла из `output_files` результата (как
`ArchiveResult._resolve_output_file_path`): ключ с `"root_relative": true` или уже начинающийся с `<plugin>/` —
`<output_dir>/<ключ>`; иначе `<output_dir>/<plugin>/<ключ>`. Ключи с `..` или абсолютные — отбрасывать. Для архива:
`archivewebpage` → `*.wacz`, `pdfcompress` → `output.pdf` (пережатый); если `pdfcompress` не
`succeeded` или не запрошен — `pdf` → `output.pdf` (исходный); метаданные `title`/`headers`/`redirects` — маленькие
JSON/текст, идут в `manifest.json`. dsStalker читает файлы правами группы на чтение `data/archive/` и считает sha256
каждого. Путь брать только из `output_dir`, собственную сборку пути не делать.

**4. Удалить** — после загрузки на Диск (или по сроку при сбое): `DELETE crawls/crawl/{crawl_id}` → 200
`{"success": true, "crawl_id", "deleted_count", "deleted_snapshots"}`. Удаление синхронное: снимки, их файлы, папка
crawl с логами и строки БД, а также опустевшие каталоги `users/<user>/{snapshots,crawls}/<дата>/<домен>/` (правка
форка в `ModelWithOutputDir.delete_output_paths`: upstream их оставлял — на диске копился датированный список
доменов-целей). 404 — уже удалён (считать успехом). `DELETE core/snapshot/{id}` **не использовать**:
он асинхронный и оставляет строку Crawl с URL цели и папку crawl. Если ответ `cli/add` потерян (таймаут, падение
dsStalker до сохранения `crawl_id`), найти такой crawl нечем — его удалит `DELETE_AFTER=1d` на стороне ArchiveBox;
задачу dsStalker ставит заново.

**Каналы выхода** — `GET ruleaks/channels` → `[{"name": "bg-sofia", "label": "Болгария (София)", "default": true,
"up": true}, …]` в порядке `RULEAKS_CHANNELS`; `[]` — каналов нет (поле `channel` не передавать). `up` — прокси
принимает TCP-соединение (≤ 2 с, параллельно; во внешний мир ничего не уходит); `up: false` — захват на этом канале не
получится, предупредить. Адреса прокси не отдаются.

Не используются: `core/snapshot/{id}` PATCH, `cli/update|remove|search|schedule`, файловые эндпоинты
`crawls/crawl/{id}/files/*`, админка и веб-страницы снимков.

## 5. Плагины

Плагины берутся из пакета `abx-plugins`, версия зафиксирована в `pyproject.toml`/`uv.lock`. В каждом запросе
dsStalker передаёт **явный список** — никогда «всё включённое».

**Поддерживаются два формата архива: WACZ и PDF.** Разрешены только:
- форматы — `archivewebpage` (WACZ: страница со всеми ресурсами, воспроизводится в ReplayWeb.page) и `pdf`;
- `pdfcompress` — плагин форка (`archivebox/ruleaks_plugins/pdfcompress/`, хук `on_Snapshot__53_pdfcompress.py`): после
  `pdf` (хуки снимка идут последовательно по номеру) пережимает `pdf/output.pdf` через `qpdf` без потерь
  (`--recompress-flate --compression-level=9 --object-streams=generate`) в `pdfcompress/output.pdf`; исходный файл
  не трогается. Если меньше не стало — кладёт копию исходного. `PDFCOMPRESS_OPTIMIZE_IMAGES=True` добавляет
  `--optimize-images` (перекодирует картинки в JPEG — с потерями; по умолчанию выключено). Нет `pdf/output.pdf` —
  `skipped`. WACZ не пережимается: это уже ZIP со сжатыми данными внутри;
- браузер — `chrome` (общий для обоих);
- метаданные для карточки архива и `manifest.json` — `title`, `favicon`, `headers`, `redirects` (`ssl` в abx-plugins 0.9.77 — пустое пространство имён без хуков, не передаётся);
- очистка страницы перед снятием — `modalcloser`, `istilldontcareaboutcookies` (баннеры кук), `ublock` (реклама,
  трекеры), `infiniscroll` (догрузка ленты).

dsStalker может передать подмножество (например, только WACZ или только PDF). Список задан в
`RULEAKS_API_ALLOWED_PLUGINS` (`deploy/archivebox.env.example`, поле `ServerConfig` в `config/common.py`):
`POST cli/add` с любым другим плагином или с пустым `plugins` отвечает 422. Тот же набор в `PLUGINS` — включённые
по умолчанию, поэтому `archivebox-cli install` ставит бинари только для них. Это ограничение API, а не runner'а:
upstream-тесты и CLI по-прежнему запускают любые незапрещённые плагины. Остальные механизмы захвата (`singlefile`,
`screenshot`, `chrome_mhtml`, `ytdlp`, `gallerydl`, `wget`, `readability`, `htmltotext`, `dom`, `hashes`, парсеры
ссылок…) не используются. Глубина всегда `depth=0`, `parser` — `url_list`.

**Запрещены всегда — блокируются кодом форка.** Конфигом их не выключить: явный список `plugins` в crawl
перекрывает `*_ENABLED=False` (upstream `config/common.py`, «Crawl PLUGINS is a frozen selector»). Поэтому
`RULEAKS_FORBIDDEN_PLUGINS` в `archivebox/plugins/discovery.py`: каталог захвата (`get_capture_plugin_catalog()`,
им пользуются runner, установка бинарей и вывод `*_ENABLED`) не содержит этих плагинов и всех, кто от них зависит;
`POST cli/add` с таким именем в `plugins` отвечает 422. Флаги `*_ENABLED=False` в `archivebox.env` — второй рубеж.
Тест: `archivebox/tests/test_ruleaks_capture_api.py`.
- `archivedotorg` — отправляет URL в Wayback Machine: публичная утечка интереса к цели;
- `twocaptcha` — обход капчи через сторонний сервис (upstream включает по умолчанию);
- `tlsnotary` — публичный верификатор видит имя хоста цели;
- ИИ-плагины (`claudecode*`, `claudechrome`, `opencode`, `importers_browser`) — содержимое уходит третьим лицам;
- облачные и SaaS-загрузчики (`box`, `canva`, `dropbox`, `figma`, `googledocs`, `googledrive`, `iclouddrive`, `mega`,
  `microsoft365`, `miro`, `nextcloud`, `notion`, `onedrive`, `protondocs`, `protondrive`, `wetransfer`) — вне задачи,
  часть действует от имени аккаунта (`canva` создаёт копию в аккаунте).

После обновления `abx-plugins` — пройти список плагинов (`ls .venv/lib/python3.13/site-packages/abx_plugins/plugins`)
и дописать новые, отправляющие данные третьим лицам.

`opentimestamps` (хэш манифеста в публичные календари) не входит в разрешённый список и выключен в `archivebox.env`.

**Поиск.** `SEARCH_BACKEND_ENGINE` по умолчанию `sonic`, и `search_backend_sonic` добавляется к **любому** списку
плагинов (демон + индекс текста страниц целей, который удаление снимка не чистит). В `archivebox.env` —
`SEARCH_BACKEND_ENGINE=` (пусто).

Соцсети (Instagram, Facebook, TikTok, X, частично VK) анонимному headless-браузеру показывают стену входа или
WAF. Профили с куками (`personas`) — отдельное решение: аккаунт, через который снимаем, рискует блокировкой и
засветкой. До этого решения используется только `Default` persona без входа.

## 6. Развёртывание в LXC без Docker

Пошаговая установка — `docs/DEPLOY.md`; здесь — почему так.

- **Пользователь и каталоги.** Системный пользователь `archivebox`; код `/srv/archivebox/app` (этот репозиторий),
  данные `/srv/archivebox/data` (`archivebox init` выполняется в нём, там же `ArchiveBox.conf`, `lib/` с бинарями
  abxpkg, `personas/`), домашний каталог для кэшей Chrome/npm `/srv/archivebox/home`. dsStalker входит в группу с
  правом чтения `data/archive/` — файлы снимков он читает напрямую. Права на запись — только у `archivebox`.
  Группа `archivebox-read` с setgid на `data/archive/users/ruleaks` (каталог служебного пользователя API, в нём
  все снимки и crawl-логи); `OUTPUT_PERMISSIONS=640` обязателен: ArchiveBox сам ставит umask из него
  (`config/django.py`) поверх `UMask=` юнита, а upstream 644 открыл бы файлы снимков всем пользователям LXC.
  Выше по пути у прочих только `x`. Ставить группу на `archive/users` бесполезно: каждая команда ArchiveBox
  возвращает ему группу `archivebox` (`create_and_chown_dir`), а `init` снимает setgid с `archive` и `archive/users`.
  Файлы, перенесённые в снимок через `rename()` (WACZ: Chrome скачивает его во временную копию персоны), setgid не
  наследуют — перед `sealed` форк отдаёт их группе каталога снимка с чтением по `OUTPUT_PERMISSIONS`
  (`share_outputs_with_dir_group`, `misc/system.py`; без setgid на каталоге — ничего не делает, симлинк `.persona`
  не обходится). Для этого `archivebox` сам входит в `archivebox-read`.
- **Окружение.** Всё — в `/srv/archivebox/archivebox.env` (600) по образцу `deploy/archivebox.env.example`: БД,
  каталоги, список «всегда выключено» (§5). Ручные команды — только через `deploy/bin/archivebox-cli` (тот же файл
  окружения): без `ARCHIVEBOX_DATABASE_ENGINE=postgres` `archivebox init` молча создаст SQLite-коллекцию.
- **Python.** 3.13 ставится через `uv` (`UV_PYTHON_INSTALL_DIR=/srv/archivebox/python uv python install 3.13`), не
  из пакетов ОС и не в `/home` (его закрывает `ProtectHome=yes`, а `.venv/bin/python` — ссылка на этот Python).
  Зависимости — `uv sync --frozen --no-dev`. Extras (`ldap`, `sonic`, `debug`) и пакеты для ненужных функций
  (`sonic-client`, `browser-cookie3`, `ipython` в рантайме) из форка убраны.
- **Бинари — только для WACZ и PDF.** Так как `PLUGINS` в `archivebox.env` перечисляет только разрешённые плагины,
  `archivebox-cli init --install` ставит в `ABXPKG_LIB_DIR` лишь: Chrome (через puppeteer), Node 24.22.1 (ровно эта
  версия, от неё же pnpm-пакеты `abxbus`, `@puppeteer/browsers`, `puppeteer`), расширения Chrome ArchiveWeb.page,
  uBlock Origin Lite и I Still Don't Care About Cookies (из Chrome Web Store), `pdftoppm` и `qpdf`. Без single-file,
  yt-dlp, ffmpeg, wget, sonic и пр. Upstream по умолчанию кладёт бинари в `~/.config/abx/lib`; в `archivebox.env` —
  `ABXPKG_LIB_DIR=/srv/archivebox/data/lib`, `HOME`/`XDG_*` — `/srv/archivebox/home`.
- **Системные пакеты (root, один раз).** `apt install poppler-utils qpdf` (`pdftoppm` для плагина `pdf`, `qpdf` для
  `pdfcompress`) и системные библиотеки Chrome (puppeteer ставит их с `--install-deps`, но для этого нужен root —
  проще поставить заранее: `npx @puppeteer/browsers install chrome --install-deps` от root либо пакеты из документации puppeteer). Ставит ли
  abxpkg Node 24.22.1 сам без root, или его надо положить в `PATH` заранее, — проверить на прототипе (§10).
- **Запуск.** systemd-юнит (`deploy/systemd/ruleaks-archivebox.service`) с `archivebox server` (BIND_ADDR по
  умолчанию `127.0.0.1:5797`; supervisord внутри поднимает `worker_uvicorn` (API), `worker_runner` (`archivebox run`)
  и watchdog). Без `ExecReload`: ArchiveBox обрабатывает SIGHUP как остановку. `KillMode=mixed` — SIGTERM сначала
  главному процессу, остатки (Chrome) добиваются по `TimeoutStopSec`.
- **Ресурсы.** Один Chrome на тяжёлой странице — 1–2 ГБ. Без лимита он отправит в OOM весь LXC вместе со
  dsStalker. В юните: `MemoryMax=`, `MemoryHigh=`, `CPUQuota=`, `TasksMax=`; внутри ArchiveBox —
  `CHROME_MEMORY_LIMIT` (по умолчанию 0) и 1–2 захвата одновременно (как ограничить число параллельных crawl —
  открытый вопрос §10). Проверить, что делегирование cgroup v2 в LXC работает (`systemctl show -p MemoryMax`).
- **Песочница Chrome.** `CHROME_SANDBOX=True` (по умолчанию) требует user namespaces внутри LXC (обычно
  `features: nesting=1` у контейнера). `--no-sandbox` для чужих страниц не допускается.
- **Ограничения systemd.** `ProtectSystem=strict`, `ReadWritePaths=/srv/archivebox/data /srv/archivebox/home`,
  `ProtectHome=yes`, `PrivateTmp=yes`, `NoNewPrivileges=yes` (совместимо с песочницей Chrome на user namespaces; setuid
  `chrome-sandbox` с ним не работает), `CapabilityBoundingSet=`, `RestrictAddressFamilies=` и пр. Нельзя:
  `RestrictNamespaces=` (песочница Chrome) и `MemoryDenyWriteExecute=` (JIT V8).

### Сетевая изоляция

Chrome открывает адреса из досье и идут по редиректам куда угодно; в upstream защиты от SSRF нет
(единственная проверка приватного адреса — в плагине `archivedotorg`). Изоляция делается фильтром nftables по
владельцу сокета (`deploy/nftables/archivebox-egress.nft`), действует на всё, что запущено от `archivebox`.
Правила вынесены в отдельную цепочку (`meta skuid archivebox jump archivebox_out`): пакеты без сокета-владельца
(NDP, IGMP, MLD ядра) фильтр не трогает — иначе запрет `ff00::/8`/`fe80::/10` сломал бы IPv6 всего контейнера.

- ответы на входящие соединения (`ct state established,related`) пропускаются — dsStalker ходит в API на 127.0.0.1;
- разрешён PostgreSQL: ровно `127.0.0.1:5432` (сервер в этом же LXC; `5432` не входит в `LOCAL_DENY_PORTS`);
- разрешён DNS только к настроенному резолверу (если это `127.0.0.53` systemd-resolved или резолвер в LAN);
- **loopback разрешён**, потому что Chrome управляется через CDP на случайном порту `127.0.0.1`, — кроме портов
  чужих локальных сервисов (TCP и UDP): dsStalker, nginx, сам API ArchiveBox (5797), всё прочее, что слушает в
  контейнере. Запрет портов действует на **любой** собственный адрес контейнера (`fib daddr type local`), а прочие
  собственные не-loopback адреса (внешний IP LXC) закрыты полностью;
- запрещены все остальные приватные и служебные диапазоны: `10/8`, `172.16/12`, `192.168/16`, `169.254/16`,
  `100.64/10`, `0/8`, TEST-NET, multicast, IPv6 ULA/link-local, IPv4-mapped/NAT64, 6to4 (`2002::/16`), Teredo;
- всё прочее (публичный интернет) разрешено.

Список запрещённых портов хрупок: новый локальный сервис открыт для Chrome, пока его порт не внесён в
`LOCAL_DENY_PORTS`. Надёжнее — unix-сокеты у локальных сервисов (см. ниже).

Фильтр по IP назначения закрывает и редиректы, и DNS-rebinding — без правки кода плагинов. Если правила nftables
внутри непривилегированного LXC не применяются, то же правило ставится на хосте Proxmox по UID пользователя
`archivebox` внутри контейнера (со сдвигом UID непривилегированного контейнера). `IPAddressDeny=` systemd в LXC
часто не работает (нужен cgroup BPF) — на него не полагаться.

Дополнительное усиление: dsStalker может слушать unix-сокет вместо TCP-порта (nginx → сокет), тогда исключение в
loopback для него не нужно.

Цели видят IP сервера — как в «Поиске личных страниц» dsStalker. Скрыть его — каналы выхода (ниже).

### Каналы выхода

Состояние: код форка готов (`api/v1_ruleaks.py`, `test_ruleaks_channels.py`); выбор канала в dsStalker — см. его
ARCHITECTURE.md; узлы, туннели и фильтр развёртываются по docs/DEPLOY.md, шаг 12.

Цель: сайт видит не адрес гипервизора, а адрес выходного узла, и выходных узлов несколько — в разных странах; канал
выбирает пользователь dsStalker для каждого захвата (и для будущего удалённого браузера). Новые узлы добавляются без
изменения кода — строкой в окружении.

```
                       ┌──────────── LXC dsstalker ─────────────────────────────────────┐
 dsStalker ─ cli/add ─▶│ ArchiveBox ─▶ Chrome захвата --proxy-server=socks5://<канал>   │
   (channel=bg-sofia)  │   uid archivebox: наружу ТОЛЬКО адреса прокси каналов (nft)     │
                       │        │ 10.77.0.2:1080        │ 127.0.0.1:1080 (канал direct)  │
                       │        ▼                       ▼                                │
                       │   wg0 10.77.0.1 ──┐      microsocks, uid archivebox-direct      │
                       └───────────────────┼──────────────┼──────────────────────────────┘
                     WireGuard (UDP, NAT   │              └─▶ интернет с адреса гипервизора
                     гипервизора, keepalive)
             ┌─────────────────────────────┼────────────────────┐
             ▼                             ▼                    ▼
   VDS Болгария 10.77.0.2        VDS <страна> 10.77.0.3        …   на каждом: wg0 + microsocks на адресе
   microsocks → сайт цели        microsocks → сайт цели             туннеля + nft (SSRF-фильтр выхода)
```

**Почему SOCKS5 на конце туннеля, а не весь трафик uid в туннель.** Маршрут по uid один на пользователя, а канал нужен
свой на каждый захват; Chrome запускается на каждый crawl (`on_CrawlSetup__90_chrome_launch`), и его аргументы
задаются в настройках crawl (`CHROME_ARGS_EXTRA`). WireGuard здесь — только защищённая связь LXC ↔ VDS (маршрут в
интернет через туннель не идёт: у пиров `AllowedIPs` = адрес туннеля), выбор выхода — адрес прокси.

**Отказ в закрытую сторону.** Пользователю `archivebox` nftables открывает наружу только адреса прокси каналов
(`deploy/nftables/archivebox-egress-channels.nft`): ни публичного интернета, ни DNS (и `127.0.0.53:53` закрыт —
systemd-resolved ходил бы наружу от своего имени). Захват без прокси, с упавшим каналом или с ошибкой в аргументах не
уходит в интернет напрямую — он не получается. Плагины, которые ходят в сеть мимо Chrome (из нашего набора —
только `favicon`, Python `urllib`), не работают; dsStalker их не заказывает. Обращения ядра к ipinfo/ipify при старте
(§10, п. 7) не уходят: без DNS они падают на разрешении имени (ошибки ядро глотает, старт дольше на секунды).

**Канал direct** (по желанию) — выход с адреса гипервизора для сайтов, которым нужен именно он: тот же SOCKS5
(`microsocks`) на `127.0.0.1:1080`, но от отдельного пользователя `archivebox-direct`, к которому применяется
нынешний фильтр «только публичный интернет» (`archivebox-egress.nft`, цепочка переезжает на этого пользователя).
Так у `archivebox` прямого выхода нет ни в каком случае, а все каналы устроены одинаково.

**Аргументы Chrome канала** (собирает форк, не клиент):
`--proxy-server=socks5://<адрес>:1080` — имена разрешаются на стороне прокси (DNS уходит с выходного узла);
`--proxy-bypass-list=<-loopback>` — и `localhost`/`127.0.0.1` из досье идут через прокси (иначе Chrome по умолчанию
ходит к ним напрямую, в loopback LXC); `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` — WebRTC не
обходит прокси (UDP через SOCKS5 Chrome не умеет — значит WebRTC без сети);
`--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE <адрес прокси>` — Chrome сам ничего не разрешает (предзагрузка DNS
не уходит мимо прокси). QUIC через прокси Chrome не использует. Аргументы добавляются к общему `CHROME_ARGS_EXTRA`.
Адрес прокси в реестре — только IP (у `archivebox` нет DNS), только `socks5://` (с `http://` Chrome не передал бы
разрешение имён выходу) — иначе реестр не загружается и API отвечает 503.

**SSRF переезжает на выходы.** Chrome отдаёт прокси любой адрес, прокси сам соединяется: фильтр по назначению нужен
на каждом выходе (`deploy/exit-node/exit-node.nft`, по uid `microsocks`): запрещены loopback (кроме своего
резолвера), приватные и служебные сети, метаданные облака `169.254.169.254`, сеть туннелей `10.77.0.0/24`. В LXC
входящие новые соединения с `wg0` запрещены — выход не может достучаться до API и сервисов LXC.

**Связь.** LXC за NAT гипервизора сам открывает туннель к каждому VDS (`PersistentKeepalive = 25`); на VDS UDP 51820
открыт только с публичного адреса гипервизора, microsocks слушает только адрес туннеля и принимает только `10.77.0.1`.
Узел — минимальный VDS (1 ядро, 1 ГБ достаточно: он только пересылает), ничего другого на нём нет, без PTR с именем
проекта, с отдельной оплатой/провайдером по возможности.

**Реестр каналов — окружение форка** (`deploy/archivebox.env.example`), dsStalker знает только имена:
`RULEAKS_CHANNELS` — JSON `{"<имя>": {"label": "<для людей>", "proxy": "socks5://<адрес>:<порт>"}}`,
`RULEAKS_DEFAULT_CHANNEL` — канал запросов без `channel` (совместимость с нынешним клиентом). Адреса прокси наружу не
отдаются. Имя канала — `[a-z0-9-]`, до 32 символов. Пустой `RULEAKS_CHANNELS` — каналов нет, Chrome ходит напрямую
(поведение upstream, до шага 12 DEPLOY.md).

Контракт API — §4.1 («Каналы выхода»). Канал захвата запоминает клиент (запись архива dsStalker): в crawl он виден
только как аргументы Chrome, а crawl удаляется после загрузки на Диск.

**dsStalker:** выбор «Канал» в окне «Архив страницы» и в «Открыть с сервера» (последний выбор помнится),
недоступные каналы помечены; в задании и записи архива на Диске (`LinkArchive.channel`) — имя и подпись канала. Удалённый браузер
(если будет) запускает Chrome с теми же аргументами канала.

**Обслуживание.** `archivebox-cli install` (npm, Chrome, расширения) ходит в интернет мимо каналов: на время установки
загружается прежний фильтр (`archivebox-egress.nft` на uid `archivebox`), потом снова `archivebox-egress-channels.nft`
(docs/DEPLOY.md, «Каналы выхода»).

## 7. PostgreSQL

Сервер PostgreSQL уже есть — в этом же LXC, общий с dsStalker; ArchiveBox подключается к `127.0.0.1:5432`. Для
ArchiveBox — **отдельная база и отдельная роль** (`deploy/sql/create-db.sql`): роль владеет только своей базой, без
`CREATEDB`/`SUPERUSER`. К базе dsStalker доступа нет: у неё отозван `CONNECT` от `PUBLIC` (по умолчанию он есть у
всех ролей, а строка `host all all 127.0.0.1/32` в `pg_hba.conf` Ubuntu пускает любую роль к любой базе). SSL не
нужен: трафик не выходит за loopback (`PGSSLMODE=disable`). База создаётся заранее — тогда `ensure_database_ready()` из `misc/db.py` только проверяет
подключение.

Настройка — штатная, без правок кода (`archivebox/config/common.py` `DatabaseConfig`):
`ARCHIVEBOX_DATABASE_ENGINE=postgres`, `…_HOST`, `…_PORT`, `…_NAME`, `…_USER`, `…_PASSWORD` в
`/srv/archivebox/archivebox.env` (его читают и юнит, и `deploy/bin/archivebox-cli`). Django подключается через
psycopg 3, поэтому `sslmode` и пр. задаются переменными libpq (`PGSSLMODE`, `PGSSLROOTCERT=…`) там же.
`SECRET_KEY` Django upstream генерирует сам и хранит в БД (`Machine.config`).

Миграции — штатные Django (`archivebox-cli init` / `archivebox-cli update --migrate-only`). Свои изменения схемы форка —
только новыми миграциями, применённые не редактируются.

## 8. Хранение на Google Диске (сторона dsStalker)

Реализуется в dsStalker; здесь — как договорённость с этим сервисом.

- **Авторизация.** OAuth пользователя со scope `drive.file` + Google Picker: пользователь не вставляет ссылку на
  папку, а выбирает её в окне Google — только тогда приложению разрешено создавать в ней файлы. Сервисный аккаунт
  не подходит (нет своей квоты в «Моём диске»), полный scope `drive` — restricted (аудит Google). Служебный
  Google-аккаунт dsStalker (мастер-токен GHunt) для этого не используется. Refresh-токены — в БД dsStalker в
  зашифрованном виде; нужен проект Google Cloud с экраном согласия, доменом и политикой конфиденциальности
  (в статусе «Testing» refresh-токен живёт 7 дней). Picker требует правок CSP в nginx (`apis.google.com`,
  `docs.google.com`).
- **Что загружается.** Два файла архива — `.wacz` и `.pdf` (или один из них), плюс `manifest.json` (URL, время,
  версии форка/плагинов, статусы плагинов, метаданные `title`/`headers`/`redirects`, sha256 каждого файла). Папка на Диске: `<выбранная папка>/<досье>/<домен> <дата>/`.
- **Запись в досье.** У веб-ссылки (`LinkItem`) — список архивов: дата, статусы, Drive file ids, sha256, размеры.
  При открытии файл сверяется с sha256 — пользователь может подменить файл на Диске.
- **Просмотр.** Drive не показывает HTML: dsStalker скачивает файл токеном владельца и показывает в
  `<iframe sandbox>` без `allow-scripts` из `blob:` (как PDF в медиа). Архивный HTML никогда не отдаётся с
  origin dsStalker — это XSS в сессию.
- **Совместный доступ.** Читатель общего досье не имеет прав на Диск владельца: файл отдаёт сервер токеном
  владельца (решение, требующее согласия владельца) либо архив виден только владельцу. Отзыв доступа или удаление
  файла — архив помечается недоступным.
- **Экспорт `.ftx`.** Архивы не попадают в файл, только записи (ссылки + хэши) необязательным ключом, добавочным к v1.
- **OPSEC.** Архивы страниц цели лежат в Google-аккаунте пользователя — Google связывает расследование с его
  личностью; интерфейс об этом предупреждает.

## 9. Политика форка

- Upstream выпускается очень часто (`0.9.78rc…`, точные пины `abx-dl`/`abx-plugins`). Форк остаётся
  **минимальным**: всё, что можно, — конфигом (§5, §6) и явным списком плагинов в запросе; в коде — только то, что
  конфигом не сделать, маленькими изолированными правками с комментарием `RuLeaks:`.
- Обновление upstream — осознанно, на зафиксированный релиз, с прогоном тестов и проверкой списка плагинов и
  значений по умолчанию (новые плагины upstream включены по умолчанию — их надо проверять на утечки).
- Удалено из upstream: Docker (Dockerfile, compose, скрипты `bin/*docker*`), релизный конвейер (PyPI/Docker/
  staging, `.github`), сайт `publicsite/` (оставлена картинка-фикстура тестов), сборка документации и сами
  upstream-доки (см. <https://github.com/ArchiveBox/ArchiveBox/wiki>), `skills/` (инструкции upstream для агентов),
  `bin/benchmark_db_backends.py`, `bin/fuzz_test.sh`, `bin/export_browser_history.sh`, dev-зависимости сборки
  документации/CI/телеметрии (sphinx…, logfire, opentelemetry, viztracer, bottle), extras `ldap`/`sonic`/`debug`,
  рантайм-зависимости `sonic-client`, `browser-cookie3`, `ipython`. Тесты на удалённые файлы Docker и тест
  включённого LDAP (нужен python-ldap) убраны. Импорт cookies из локального браузера в persona
  (`personas/importers.py`, `browser_cookie3`) без пакета падает ImportError — на сервере не используется. Ветки кода
  `IN_DOCKER` оставлены — они безвредны, а их вырезание увеличило бы расхождение с upstream.
- Неиспользуемые части upstream (поиск, импортёры, memento, progressmonitor, LDAP, MCP, расписания, вебхуки,
  админка и шаблоны, лишние CLI-команды) **не вырезаются**: они спят, если их не настраивать, а удаление задело бы
  миграции и импорты в core/api/services. Выключаются конфигом (§5, `deploy/archivebox.env.example`).
- Правки кода форка (`grep -rn "RuLeaks:" archivebox`): запрет плагинов (`plugins/discovery.py`,
  `config/common.py`, `services/runner.py`, `services/process_service.py`, `api/v1_cli.py`), allowlist API
  `RULEAKS_API_ALLOWED_PLUGINS` (`config/common.py` `ServerConfig`, `api/v1_cli.py`), поле `output_dir` в
  `SnapshotSchema` (`api/v1_core.py`), собственный плагин `pdfcompress` (`ruleaks_plugins/`, подключён в
  `get_plugin_catalog()` в `plugins/discovery.py`), строка версии в логе службы (`archivebox server` первой
  строкой пишет `[i] RuLeaks.ArchiveBox commit <12 знаков> (ArchiveBox 0.9.77, abx-plugins …, abx-dl …, abxpkg …)`,
  `get_RULEAKS_VERSION_LINE()` в `config/version.py`; номеров релизов у форка нет — версия = коммит из `.git`, при
  копировании кода без `.git` — `unknown`); тесты — `tests/test_ruleaks_capture_api.py` и поправленные
  upstream-тесты, которые использовали запрещённые плагины как пример.
- bumpver: `tag=false`, `push=false` — форк не выпускает релизы.

## 10. Открытые вопросы (проверить прототипом)

1. Применяются ли правила nftables внутри LXC, работает ли делегирование cgroup v2 и user namespaces для песочницы
   Chrome.
2. Не обращаются ли внутренние части ArchiveBox (хуки, orchestrator) к собственному API по `127.0.0.1:5797` —
   иначе запрет этого порта для `archivebox` придётся снять.
3. Picker + `drive.file`: создание файлов в выбранной папке (источники расходятся).
4. Доля успешных снимков соцсетей без входа; нужны ли personas.
5. Время и память захвата в LXC; сколько захватов одновременно и чем ограничить число параллельных crawl
   (`CRAWL_MAX_CONCURRENT_SNAPSHOTS` — только внутри одного crawl).
6. Соблюдается ли `snapshot_max_size` и прерывает ли `crawl_timeout` уже запущенный хук (код в `abx-dl`).
7. Ядро при старте обращается к ipinfo.io / ipify / ipapi.co (`machine/detect.py`, публичный IP и провайдер) — целей не
   раскрывает, но это лишние сторонние контакты. nftables их не остановит (публичный интернет разрешён); убрать —
   только правкой `RuLeaks:`.
8. Каналы выхода: создаётся ли интерфейс WireGuard в непривилегированном LXC (`ip link add … type wireguard`;
   иначе туннель на гипервизоре с маршрутом `10.77.0.0/24` в LXC или `wireguard-go`); насколько дольше старт без DNS
   (п. 7); обновляются ли расширения Chrome (ublock и др.) через прокси. Проверено тестом: `CHROME_ARGS_EXTRA` из
   настроек crawl доходит до Chrome, страница идёт через прокси канала, с упавшим прокси не снимается.
