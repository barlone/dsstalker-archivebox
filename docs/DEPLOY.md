# Развёртывание RuLeaks.ArchiveBox на сервере

Пошаговая установка сервиса захвата (WACZ + PDF) в тот же LXC, где работает dsStalker. Почему сделано именно так —
`docs/ARCHITECTURE.md` (§4.1 — контракт API, §5 — плагины, §6 — развёртывание, §7 — PostgreSQL). Файлы-образцы —
в `deploy/`.

Все команды — от `root` внутри LXC, если не сказано иначе. Значения в `<угловых скобках>` заменить.

| Что | Где |
|---|---|
| Код (этот репозиторий) и `.venv` | `/srv/archivebox/app` (владелец root, только чтение для сервиса) |
| Python 3.13 (uv) | `/srv/archivebox/python` |
| Данные коллекции, бинари плагинов (`lib/`) | `/srv/archivebox/data` (владелец `archivebox`) |
| `HOME` сервиса: кэши Chrome/npm | `/srv/archivebox/home` |
| Окружение и секреты | `/srv/archivebox/archivebox.env` (600) |
| API | `127.0.0.1:5797`, только loopback, nginx не проксирует |

## 0. Требования к LXC (на хосте Proxmox)

1. **User namespaces** для песочницы Chrome: в конфиге контейнера `features: nesting=1`. Внутри LXC проверить:
   `unshare -Ur true && echo ok`. Без этого Chrome не запустится, а `--no-sandbox` не допускается.
2. **cgroup v2 с делегированием** — иначе `MemoryMax=` юнита не работает и Chrome может уронить весь LXC.
   Проверка сейчас (до установки юнита): `stat -fc %T /sys/fs/cgroup` → `cgroup2fs`;
   `cat /sys/fs/cgroup/cgroup.controllers` содержит `cpu memory pids`; временный юнит получает лимит:
   `systemd-run --unit=cgtest -p MemoryMax=256M sleep 60`, затем
   `cat /sys/fs/cgroup/system.slice/cgtest.service/memory.max` → `268435456`, `systemctl stop cgtest`.
   Проверка после шага 10 (юнит установлен и запущен): `systemctl show ruleaks-archivebox -p MemoryMax` показывает
   `4294967296`, а `cat /sys/fs/cgroup/system.slice/ruleaks-archivebox.service/memory.max` — то же число.
   До шага 10 первая команда даёт `MemoryMax=infinity`, а файла нет: юнита ещё не существует.
3. **nftables внутри LXC** (шаг 6). Если правила в непривилегированном контейнере не применяются — то же правило
   ставится на хосте по UID `archivebox` со сдвигом UID контейнера (ARCHITECTURE.md §6). Нужны модули
   `nft_fib_ipv4`/`nft_fib_ipv6` в ядре хоста (в Proxmox есть).
4. **`/dev/shm`** не меньше 512 МБ (Chrome держит там общую память): `df -h /dev/shm`.
5. Память: под сервис заложено 3–4 ГБ (`MemoryHigh=3G`, `MemoryMax=4G` в юните) сверх того, что нужно dsStalker.

## 1. Системные пакеты

Debian 12 / Ubuntu 22.04+:

```bash
apt update
apt install -y git curl ca-certificates sudo nftables poppler-utils qpdf \
  fonts-liberation fonts-noto-core fonts-noto-color-emoji \
  libasound2 libatk-bridge2.0-0 libatk1.0-0 libcairo2 libcups2 libdbus-1-3 libexpat1 libfontconfig1 libgbm1 \
  libglib2.0-0 libgtk-3-0 libnspr4 libnss3 libpango-1.0-0 libpangocairo-1.0-0 libx11-6 libx11-xcb1 libxcb1 \
  libxcomposite1 libxcursor1 libxdamage1 libxext6 libxfixes3 libxi6 libxkbcommon0 libxrandr2 libxrender1 \
  libxss1 libxtst6 xdg-utils
```

- `poppler-utils` — `pdftoppm` для плагина `pdf`; `qpdf` — пережатие PDF (плагин форка `pdfcompress`).
- `libasound2 … xdg-utils` — системные библиотеки Chrome (puppeteer ставит их сам только от root, поэтому заранее).
  В Debian 13 / Ubuntu 24.04 (переход на 64-битный time_t) часть пакетов переименована с суффиксом `t64`:
  `libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libcups2t64 libglib2.0-0t64 libgtk-3-0t64` вместо
  одноимённых без суффикса.
- Шрифты — чтобы кириллица и эмодзи в PDF не превращались в квадраты.

## 2. Пользователи, группы, каталоги

```bash
useradd --system --home-dir /srv/archivebox/home --shell /usr/sbin/nologin archivebox
groupadd --system archivebox-read
usermod -aG archivebox-read <пользователь dsStalker>     # например foottracker
usermod -aG archivebox-read archivebox                    # чтобы сервис мог отдать группе перенесённые файлы (шаг 8)

install -d -o root       -g root        -m 711 /srv/archivebox
install -d -o root       -g root        -m 755 /srv/archivebox/app /srv/archivebox/python
install -d -o archivebox -g archivebox  -m 711 /srv/archivebox/data
install -d -o archivebox -g archivebox  -m 700 /srv/archivebox/home
```

`711` у `/srv/archivebox` и `data/` — dsStalker проходит к `data/archive/`, но не видит список файлов в `data/`
(там `ArchiveBox.conf`, логи, `lib/`).

## 3. Код и Python

```bash
umask 022                                                                             # код и .venv читает archivebox
curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh   # uv; или: pip install uv
git clone <url репозитория> /srv/archivebox/app                                      # или rsync с машины разработки
cd /srv/archivebox/app
export UV_PYTHON_INSTALL_DIR=/srv/archivebox/python
uv python install 3.13
uv sync --frozen --no-dev --python 3.13
/srv/archivebox/app/.venv/bin/archivebox version | head -3
```

- Python ставится в `/srv/archivebox/python`, а не в `~/.local`: юнит закрывает `/home` (`ProtectHome=yes`), а
  `.venv/bin/python` — ссылка на этот Python.
- `--no-dev`: тестовые и dev-пакеты на сервере не нужны (≈230 МБ против ≈700 МБ).
- Код и `.venv` принадлежат root: сервис не может их изменить.

## 4. PostgreSQL

PostgreSQL — в этом же LXC. Суперпользователем (`sudo -u postgres psql`) выполнить `deploy/sql/create-db.sql`,
подставив пароль из `openssl rand -hex 24` (hex — без `/+=`, удобных для env-файла).

В `pg_hba.conf` (`SHOW hba_file;`) — выше общих строк `host all all …` (срабатывает первая подходящая), затем
`SELECT pg_reload_conf();`:

```
host archivebox archivebox 127.0.0.1/32 scram-sha-256
```

SSL не нужен: соединение не выходит за loopback. Базу dsStalker роли `archivebox` не открывать: у неё должен быть
отозван `CONNECT` от `PUBLIC` (последние строки `create-db.sql`). Проверка — из LXC:

```bash
read -rs PGPASSWORD && export PGPASSWORD
/srv/archivebox/app/.venv/bin/python -c "import psycopg; psycopg.connect(host='127.0.0.1', dbname='archivebox', user='archivebox', sslmode='disable'); print('ok')"
/srv/archivebox/app/.venv/bin/python -c "import psycopg; psycopg.connect(host='127.0.0.1', dbname='<база dsStalker>', user='archivebox', sslmode='disable')"   # → permission denied
unset PGPASSWORD
```

## 5. Окружение

```bash
install -o archivebox -g archivebox -m 600 /srv/archivebox/app/deploy/archivebox.env.example /srv/archivebox/archivebox.env
nano /srv/archivebox/archivebox.env
```

Заменить: `ARCHIVEBOX_DATABASE_PASSWORD` (хост `127.0.0.1` и `PGSSLMODE=disable` уже стоят — PostgreSQL в этом
же LXC). Остальное оставить как в образце — там список «всегда выключено» (`PERMISSIONS=private`,
`PUBLIC_INDEX=False`, пустой `SEARCH_BACKEND_ENGINE`), `OUTPUT_PERMISSIONS=640`, allowlist WACZ/PDF
(`RULEAKS_API_ALLOWED_PLUGINS`, `PLUGINS`) и каталоги (`ABXPKG_LIB_DIR`, `HOME`, `XDG_*`).

Обёртка для ручных команд (тот же файл окружения, запуск от `archivebox`):

```bash
install -m 755 /srv/archivebox/app/deploy/bin/archivebox-cli /usr/local/bin/
install -m 755 /srv/archivebox/app/deploy/bin/archivebox-update /usr/local/bin/   # обновление кода, раздел «Обновление»
```

Дальше все команды ArchiveBox — **только через `archivebox-cli`**: голый `archivebox init` без окружения молча
создаст SQLite-коллекцию.

## 6. Фильтр исходящего трафика (nftables)

```bash
install -d /etc/nftables.d
install -m 644 /srv/archivebox/app/deploy/nftables/archivebox-egress.nft /etc/nftables.d/
nano /etc/nftables.d/archivebox-egress.nft
```

Заменить `PG_HOST`, `DNS_HOST` (`127.0.0.53` при systemd-resolved, иначе резолвер из `/etc/resolv.conf`) и
`LOCAL_DENY_PORTS` — порты **всех** сервисов, слушающих в контейнере, кроме PostgreSQL 5432 и DNS 53 (на боевом LXC:
sshd 22, postfix 25, dsStalker 3001, 5797, nginx сайта 8080 и плеера WACZ 8081; новый сервис — новый порт сюда;
`ss -ltnup`). В `/etc/nftables.conf` добавить строку `include "/etc/nftables.d/*.nft"`, затем:

```bash
nft -c -f /etc/nftables.conf && systemctl enable --now nftables && systemctl reload nftables
nft list table inet archivebox_egress
sudo -u archivebox curl -m5 -sS http://10.0.0.1/ ; echo "→ должно оборваться"
sudo -u archivebox curl -m5 -sS http://127.0.0.1:<порт dsStalker>/ ; echo "→ должно оборваться"
sudo -u archivebox curl -m5 -sSo /dev/null -w '%{http_code}\n' https://example.com/   # → 200
```

Юнит сервиса требует `nftables.service` (`Requires=`): без фильтра он не стартует.

## 7. Коллекция и бинари плагинов

```bash
archivebox-cli init --install
```

`init` создаёт схему в PostgreSQL (миграции) и папки коллекции; `--install` ставит бинари **только** для плагинов
из `PLUGINS` в `/srv/archivebox/data/lib`: Chrome (puppeteer), Node 24.22.1 и pnpm-пакеты, расширения Chrome
ArchiveWeb.page, uBlock Origin Lite, I Still Don't Care About Cookies, `pdftoppm` и `qpdf` (из шага 1). Нужен выход в
интернет (npm, Chrome Web Store, storage.googleapis.com) — фильтр шага 6 его не закрывает.

Если установка Node падает (провайдер требует ровно 24.22.1), поставить эту версию вручную от root и повторить:

```bash
curl -fsSLO https://nodejs.org/dist/v24.22.1/node-v24.22.1-linux-x64.tar.xz
tar -xJf node-v24.22.1-linux-x64.tar.xz -C /usr/local --strip-components=1
node --version && archivebox-cli install
```

**Chrome падает с `sudo: a password is required`.** Плагин `chrome` upstream ставит браузер командой
`browsers install chrome@<версия> --install-deps` (`abx_plugins/plugins/chrome/config.json`); `--install-deps` ставит
системные библиотеки через apt и требует root, а abxpkg после отказа пробует `sudo -n` — у `archivebox` sudo нет и
не должно быть. Библиотеки уже стоят (шаг 1), поэтому браузер скачивается вручную без `--install-deps` в тот же
кэш, после чего `install` его находит. Версия — из сообщения об ошибке или из `journalctl -t sudo` (`COMMAND=…`):

```bash
sudo -u archivebox bash -c 'umask 0027; cd /srv/archivebox/data/lib/puppeteer && HOME=/srv/archivebox/home PATH=/srv/archivebox/data/lib/node/bin:$PATH /srv/archivebox/data/lib/pnpm/packages/puppeteer/node_modules/.bin/browsers install chrome@156.0.8078.47 --path=/srv/archivebox/data/lib/puppeteer/cache'
ldd /srv/archivebox/data/lib/puppeteer/cache/chrome/linux-*/chrome-linux64/chrome | grep 'not found'   # → пусто
archivebox-cli install
```

То же — после каждого обновления upstream, меняющего версию Chrome. Установку от root не запускать: бинари
окажутся у root, и сервис не сможет их читать и обновлять.

Проверка: `archivebox-cli version` — у `chromium`, `node`, `archivewebpage`, `ublock`, `istilldontcareaboutcookies`,
`pdftoppm`, `qpdf` найден путь, остальные плагины `disabled`. `PACKAGE_DIR … invalid` — косметика: upstream проверяет бит
исполнения у `archivebox/__main__.py`, а сервис запускается через `.venv/bin/archivebox`.

## 8. Права на чтение снимков для dsStalker

Снимки лежат в `data/archive/users/<пользователь API>/` — у нас `ruleaks` (шаг 9). Этот каталог заранее, до
первого захвата, создаётся с группой `archivebox-read` и setgid:

```bash
install -d -o archivebox -g archivebox-read -m 2751 /srv/archivebox/data/archive/users/ruleaks
```

Setgid-бит: новые папки и файлы снимков наследуют группу `archivebox-read`, а `OUTPUT_PERMISSIONS=640` даёт
группе чтение. Выше по пути (`data`, `archive`, `archive/users`) у прочих есть `x` — dsStalker проходит, но не
видит списков. Группу ставить именно на `users/ruleaks`, а не выше: каждая команда ArchiveBox, включая старт
сервиса, возвращает `archive/users` группу `archivebox` (`create_and_chown_dir` в `misc/checks.py`), а `init`
снимает setgid с `archive` и `archive/users` (`chmod` по `OUTPUT_PERMISSIONS`); `users/ruleaks` они не трогают.

Если захваты уже были (каталог создан без группы) — исправить существующее:

```bash
cd /srv/archivebox/data/archive/users/ruleaks
chgrp -R archivebox-read . && find . -type d -exec chmod g+s {} +
```

Setgid передаёт группу только файлам, созданным в каталоге. WACZ создаёт Chrome во временной копии персоны
(`TMP_DIR/personas/…/chrome_downloads`), и плагин `archivewebpage` переносит его в снимок через `rename()` — файл
остаётся с группой `archivebox`, и dsStalker получает `EACCES`. Поэтому перед `sealed` форк отдаёт такие файлы
группе каталога снимка (`share_outputs_with_dir_group` в `misc/system.py`). Сменить группу файла процесс может
только на свою, поэтому `archivebox` должен состоять в `archivebox-read` (шаг 2); если сервис был запущен до
`usermod`, — `systemctl restart ruleaks-archivebox`. Иначе в журнале службы: `cannot give … group …`.
Ставить группу на `personas/Default/chrome_downloads` бесполезно: Chrome пишет не туда.

Проверка — после захвата на шаге 11: `sudo -u foottracker head -c 4 <output_dir>/pdf/output.pdf` → `%PDF` и
`sudo -u foottracker head -c 2 <output_dir>/archivewebpage/archivewebpage.wacz` → `PK`.

## 9. Служебный пользователь API и токен

Суперпользователь без пароля (войти по паролю нельзя, `auth/get_api_token` для него бесполезен) и бессрочный токен:

```bash
archivebox-cli manage createsuperuser --noinput --username ruleaks --email ruleaks@localhost
archivebox-cli manage shell -c "
from django.contrib.auth import get_user_model
from archivebox.api.models import APIToken
print(APIToken.objects.create(created_by=get_user_model().objects.get(username='ruleaks'), expires=None).token)
"
```

Напечатанный токен (32 символа) — в `config.ini` dsStalker; больше нигде не хранить. Перевыпуск: удалить старый
(`APIToken.objects.filter(token='<старый>').delete()` тем же способом) и создать новый.

## 10. Запуск

```bash
install -m 644 /srv/archivebox/app/deploy/systemd/ruleaks-archivebox.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ruleaks-archivebox
systemctl status ruleaks-archivebox --no-pager
journalctl -u ruleaks-archivebox -f        # логи
journalctl -u ruleaks-archivebox -b | grep "RuLeaks.ArchiveBox commit" | tail -1   # запущенная версия (коммит)
```

Пути и лимиты (`MemoryHigh`, `MemoryMax`, `CPUQuota`) в юните — под конкретный LXC.

## 11. Проверка

```bash
TOKEN=<токен из шага 9>
H="X-ArchiveBox-API-Key: $TOKEN"
curl -s http://127.0.0.1:5797/health/                                   # OK
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5797/public/  # 302 (вход), не 200

# запрещённый плагин → 422
curl -s -o /dev/null -w '%{http_code}\n' -H "$H" -H 'Content-Type: application/json' \
  -d '{"urls":["https://example.com/"],"plugins":"singlefile"}' http://127.0.0.1:5797/api/v1/cli/add

# настоящий захват WACZ + PDF
curl -s -H "$H" -H 'Content-Type: application/json' -d '{"urls":["https://example.com/"],
  "plugins":"chrome,archivewebpage,pdf,pdfcompress,title,favicon,headers,redirects,modalcloser,istilldontcareaboutcookies,ublock,infiniscroll",
  "depth":0,"parser":"url_list","only_new":false,"persona":"Default"}' http://127.0.0.1:5797/api/v1/cli/add
# → result.crawl_id; ждать status == "sealed":
curl -s -H "$H" "http://127.0.0.1:5797/api/v1/core/snapshots?crawl_id=<crawl_id>&with_archiveresults=true"
# файлы — в output_dir из ответа: archivewebpage/*.wacz, pdfcompress/output.pdf (пережатый PDF;
# pdf/output.pdf — исходный); читаются пользователем dsStalker:
sudo -u <пользователь dsStalker> ls -l <output_dir>/pdf/
# удаление
curl -s -X DELETE -H "$H" http://127.0.0.1:5797/api/v1/crawls/crawl/<crawl_id>   # success: true; повторно — 404
```

Если `pdf`, `pdfcompress` или `archivewebpage` в `archiveresults` со статусом `failed` — текст ошибки в `output_str`; частые
причины: нет user namespaces (Chrome не стартует), нет системных библиотек, мало `/dev/shm`.

## 12. Каналы выхода

Схема и все решения — `docs/ARCHITECTURE.md` §6, «Каналы выхода». Шаги А–Б ничего не ломают (туннели и прокси),
**шаг В — фильтр «только каналы» и `RULEAKS_CHANNELS` вместе**, на версиях форка и dsStalker с каналами. По
отдельности захваты не получаются: без канала Chrome идёт напрямую, а новый фильтр это запрещает; с каналом, но со
старым фильтром прокси в туннеле (`10.77.0.0/24` — частная сеть) для `archivebox` закрыт — навигация висит до
таймаута, на узле соединений нет.

Адреса: LXC в туннелях — `10.77.0.1`, узел N — `10.77.0.N` (Болгария — `10.77.0.2`), SOCKS5 — порт 1080.

### А. Выходной узел (на каждом VDS)

Debian 12/13 или Ubuntu 24.04, ничего постороннего. Входить по IPv4 (SSH в фильтре — только IPv4); вторую
SSH-сессию держать открытой, пока не проверен вход заново.

```bash
apt update && apt full-upgrade
apt install --no-install-recommends nftables wireguard-tools systemd-resolved   # resolved: DNS для microsocks — 127.0.0.53
# Debian не даёт resolved ни DNS-серверов, ни запасных: взять прежние из /etc/.resolv.conf.systemd-resolved.bak
# (частные адреса провайдера фильтр microsocks не пропустит — тогда публичные); LLMNR/mDNS узлу не нужны
mkdir -p /etc/systemd/resolved.conf.d
printf '[Resolve]\nDNS=1.1.1.1 8.8.8.8\nLLMNR=no\nMulticastDNS=no\n' > /etc/systemd/resolved.conf.d/upstream.conf
systemctl restart systemd-resolved
resolvectl status | head; getent hosts example.com                              # резолвер работает
# microsocks пробует только первый адрес имени, без перехода на другой: при сбое IPv6 сайт «недоступен».
# Сначала IPv4 (сайты только с IPv6 откроются по IPv6):
echo 'precedence ::ffff:0:0/96  100' >> /etc/gai.conf
getent ahosts example.com | head -1                                             # → IPv4-адрес
ss -ltnp | grep sshd                  # порт SSH → SSH_PORT в фильтре
useradd --system --no-create-home --shell /usr/sbin/nologin microsocks   # до фильтра: nft ищет его по имени
nano /etc/nftables.conf               # = deploy/exit-node/exit-node.nft: HYPERVISOR_IP, SSH_FROM, SSH_PORT — свои
nft -c -f /etc/nftables.conf
# страховка: если после включения фильтра войти не выйдет, через 3 минуты правила сбросятся сами
systemd-run --on-active=180 --unit=nft-rollback /usr/sbin/nft flush ruleset
systemctl enable nftables && systemctl restart nftables
#   …в НОВОЙ ssh-сессии вход получился → отменить страховку:
systemctl stop nft-rollback.timer
apt install --no-install-recommends microsocks
systemctl disable --now microsocks 2>/dev/null; true   # если пакет принёс свой юнит — заменяется нашим ниже
umask 077; wg genkey | tee /etc/wireguard/node.key | wg pubkey > /etc/wireguard/node.pub
```

Дальше — ключ LXC (шаг Б, `lxc.pub`) и:

```bash
nano /etc/wireguard/wg0.conf          # по deploy/exit-node/wg0.conf.example: Address 10.77.0.N, ключ узла, ключ LXC
nano /etc/systemd/system/microsocks.service   # = deploy/exit-node/microsocks.service, -i 10.77.0.N
systemctl daemon-reload && systemctl enable --now wg-quick@wg0 microsocks
ss -ltnp | grep 1080                  # → только 10.77.0.N:1080
```

Прежде чем добавлять канал: открываются ли с узла нужные сайты (`curl -sI --max-time 15 https://<сайт>/`) — узел
в другой стране не поможет с сайтами, закрытыми для неё. PTR узла — без имени проекта.

### Б. LXC: туннели и канал direct

```bash
ip link add wgtest type wireguard && ip link del wgtest && echo "wireguard в LXC работает"
apt install --no-install-recommends wireguard-tools microsocks
umask 077; wg genkey | tee /etc/wireguard/lxc.key | wg pubkey > /etc/wireguard/lxc.pub
nano /etc/wireguard/wg0.conf          # по deploy/wireguard/wg0.lxc.conf.example: [Peer] на каждый узел
install -m 644 /srv/archivebox/app/deploy/nftables/wg-channels-input.nft /etc/nftables.d/
nft -c -f /etc/nftables.conf && systemctl reload nftables
systemctl enable --now wg-quick@wg0
wg show                               # у каждого пира — latest handshake
curl -m10 -sS -x socks5h://10.77.0.2:1080 -o /dev/null -w '%{http_code}\n' https://example.com/   # от root → 200
```

Если `ip link add … type wireguard` в LXC запрещён — туннель на гипервизоре (`wg0` там, маршрут `10.77.0.0/24`
через `vmbr192` на `192.168.0.209`) или `wireguard-go` в LXC; решить до шага В.

Канал direct (выход с адреса гипервизора) — по желанию:

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin archivebox-direct
install -m 644 /srv/archivebox/app/deploy/nftables/archivebox-direct-egress.nft /etc/nftables.d/
install -m 644 /srv/archivebox/app/deploy/systemd/archivebox-direct-socks.service /etc/systemd/system/
nft -c -f /etc/nftables.conf && systemctl reload nftables
systemctl daemon-reload && systemctl enable --now archivebox-direct-socks
curl -m10 -sS -x socks5h://127.0.0.1:1080 -o /dev/null -w '%{http_code}\n' https://example.com/   # → 200
curl -m5 -sS -x socks5h://127.0.0.1:1080 http://127.0.0.1:3001/ ; echo "→ должно оборваться"
```

### В. Фильтр «только каналы» (вместе с `RULEAKS_CHANNELS`)

```bash
install -d /etc/nftables.maintenance
mv /etc/nftables.d/archivebox-egress.nft /etc/nftables.maintenance/
install -m 644 /srv/archivebox/app/deploy/nftables/archivebox-egress-channels.nft /etc/nftables.d/
nano /etc/nftables.d/archivebox-egress-channels.nft   # CHANNEL_PROXIES — все узлы; LOCAL_DENY_PORTS — как было + 53
nft -c -f /etc/nftables.conf && systemctl reload nftables
sudo -u archivebox curl -m5 -sS https://example.com/ ; echo "→ должно оборваться"
sudo -u archivebox curl -m5 -sS http://1.1.1.1/ ; echo "→ должно оборваться"
sudo -u archivebox curl -m10 -sS -x socks5h://10.77.0.2:1080 -o /dev/null -w '%{http_code}\n' https://example.com/  # → 200
sudo -u archivebox curl -m10 -sS -x socks5h://10.77.0.2:1080 http://10.77.0.1:5797/ ; echo "→ должно оборваться"
sudo -u archivebox curl -m10 -sS -x socks5h://10.77.0.2:1080 http://169.254.169.254/ ; echo "→ должно оборваться"
```

В `/srv/archivebox/archivebox.env` — `RULEAKS_CHANNELS`, `RULEAKS_DEFAULT_CHANNEL` (`deploy/archivebox.env.example`),
`systemctl restart ruleaks-archivebox`. Проверка после захвата через канал: адрес, который видел сайт, — адрес узла
(на узле `ss -tnp | grep microsocks` во время захвата), а счётчик `counter drop` в
`nft list chain inet archivebox_egress archivebox_out` не растёт — Chrome не пытался выйти мимо прокси.

**Обслуживание** (`archivebox-cli install`, обновление расширений) идёт мимо каналов — на время установки прежний
фильтр, потом снова каналы:

```bash
nft -f /etc/nftables.maintenance/archivebox-egress.nft
archivebox-cli install
nft -f /etc/nftables.d/archivebox-egress-channels.nft
```

### Г. Новый канал

Узел по шагу А (следующий `10.77.0.N`), в LXC — `[Peer]` в `/etc/wireguard/wg0.conf` и
`wg syncconf wg0 <(wg-quick strip wg0)`, адрес в `CHANNEL_PROXIES` и `systemctl reload nftables`, канал в
`RULEAKS_CHANNELS` и `systemctl restart ruleaks-archivebox`. Код не меняется. Убрать канал — в обратном порядке.

## Обновление

От root, одной командой:

```bash
archivebox-update              # или archivebox-update --install, если сменились версии плагинов
```

Скрипт (`deploy/bin/archivebox-update`): `umask 022`, `git pull --ff-only`, `uv sync --frozen --no-dev`,
`chmod -R go+rX /srv/archivebox/app`, `archivebox-cli init` (миграции; права `users/ruleaks` из шага 8 не трогает),
перезапуск службы и проверка, что в логе появилась строка `RuLeaks.ArchiveBox commit <HEAD>`; иначе печатает хвост
лога и выходит с ошибкой. Вручную `git pull` не делать: при строгой umask root (077/027) новые и изменённые файлы
остаются без чтения для `archivebox`, и служба падает с `PermissionError` на импорте. Если это уже случилось —
`chmod -R go+rX /srv/archivebox/app && systemctl restart ruleaks-archivebox`.

Сам скрипт обновляется вместе с кодом; после его изменения — повторить `install` из шага 5.

Перед обновлением upstream-версии внутри форка — `docs/ARCHITECTURE.md` §9: пройти список плагинов и
`RULEAKS_FORBIDDEN_PLUGINS`.

## Что не нужно

- Docker, nginx-прокси для API, `archivebox schedule`, поиск (sonic), публичный индекс, LDAP — не используются.
- Резервные копии `data/`: снимки живут минуты–часы, долговременно архивы лежат на Google Диске пользователей.
  В PostgreSQL ценны только служебный пользователь и токен — их проще перевыпустить (шаг 9).
