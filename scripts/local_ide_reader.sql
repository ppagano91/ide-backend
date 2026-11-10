-- Local development role for geographic schemas in the same database as ide_catalog.
-- Replace the password before running. Do not commit a real password.
-- This script is not executed by the application or by the tests.
--
-- It grants only CONNECT, USAGE, and SELECT. It does not change ide_catalog,
-- does not revoke privileges from existing users, and does not grant predefined roles.

CREATE ROLE ide_reader
    LOGIN
    PASSWORD 'change-me'
    NOSUPERUSER
    NOCREATEDB
    NOCREATEROLE
    NOBYPASSRLS
    NOINHERIT;

GRANT CONNECT ON DATABASE ide TO ide_reader;

GRANT USAGE ON SCHEMA transporte, cultura, catastro, educacion TO ide_reader;

GRANT SELECT ON ALL TABLES IN SCHEMA transporte TO ide_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA cultura TO ide_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA catastro TO ide_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA educacion TO ide_reader;

-- Tables created later are not covered by ALL TABLES. Repeat the SELECT grant
-- for those tables, or ask the table owner to add a default privilege for this role.
-- Do not grant pg_read_all_data, pg_write_all_data, or membership in the catalog role.
