# RuLeaks.ArchiveBox

Форк [ArchiveBox](https://github.com/ArchiveBox/ArchiveBox) 0.9.77 (MIT, см. `LICENSE`) — внутренний сервис
захвата веб-страниц для досье RuLeaks.dsStalker. Работает в том же LXC, что и dsStalker, без Docker, с PostgreSQL;
dsStalker обращается к нему по REST API на `127.0.0.1:5797` и сам загружает архивы на Google Диск пользователя.

- Архитектура и решения: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Развёртывание по шагам: [docs/DEPLOY.md](docs/DEPLOY.md); образцы — `deploy/` (SQL, env, systemd, nftables, `archivebox-cli`)
- Документация upstream (0.9.77): <https://github.com/ArchiveBox/ArchiveBox/wiki> — здесь не хранится
