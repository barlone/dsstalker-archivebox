-- RuLeaks.ArchiveBox: роль и база на существующем сервере PostgreSQL (docs/ARCHITECTURE.md §7).
-- Выполняется суперпользователем в psql на сервере БД. Чистый SQL, без мета-команд psql.
-- Пароль заменить; тот же пароль — в ARCHIVEBOX_DATABASE_PASSWORD сервиса.

CREATE ROLE archivebox LOGIN PASSWORD 'CHANGE_ME' NOSUPERUSER NOCREATEDB NOCREATEROLE;

CREATE DATABASE archivebox OWNER archivebox ENCODING 'UTF8' TEMPLATE template0;

REVOKE ALL ON DATABASE archivebox FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE archivebox TO archivebox;

-- В pg_hba.conf: разрешить роли archivebox только базу archivebox и только с адреса LXC приложения, например
--   hostssl archivebox archivebox <ip LXC>/32 scram-sha-256
-- Базу Следопыта этой роли не открывать.
