-- RuLeaks.ArchiveBox: роль и база на существующем сервере PostgreSQL (docs/ARCHITECTURE.md §7).
-- Выполняется суперпользователем в psql на сервере БД. Чистый SQL, без мета-команд psql.
-- Пароль заменить; тот же пароль — в ARCHIVEBOX_DATABASE_PASSWORD сервиса.

CREATE ROLE archivebox LOGIN PASSWORD 'CHANGE_ME' NOSUPERUSER NOCREATEDB NOCREATEROLE;

-- Локаль C: сортировка не зависит от версии glibc (индексы не ломаются при обновлении ОС); ArchiveBox русская
-- сортировка не нужна — он хранит URL, UUID и служебные строки.
CREATE DATABASE archivebox OWNER archivebox ENCODING 'UTF8' LOCALE 'C' TEMPLATE template0;

REVOKE ALL ON DATABASE archivebox FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE archivebox TO archivebox;

-- Базу dsStalker этой роли не открывать: CONNECT по умолчанию есть у PUBLIC, а строка
-- `host all all 127.0.0.1/32` в pg_hba.conf Ubuntu пускает любую роль к любой базе. Имена подставить:
-- REVOKE CONNECT ON DATABASE <база dsStalker> FROM PUBLIC;
-- GRANT CONNECT ON DATABASE <база dsStalker> TO <роль dsStalker>;

-- В pg_hba.conf (PostgreSQL в этом же LXC), выше общих строк `host all all …`:
--   host archivebox archivebox 127.0.0.1/32 scram-sha-256
