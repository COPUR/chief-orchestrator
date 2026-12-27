-- PLT-196 (RULE-DB-14 & RULE-SEC-10): Separate DDL owner from NOSUPERUSER NOBYPASSRLS runtime DML role + pgAudit
CREATE EXTENSION IF NOT EXISTS pgaudit;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chief_release_ddl') THEN
    CREATE ROLE chief_release_ddl NOLOGIN NOSUPERUSER NOBYPASSRLS;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chief_release_app') THEN
    CREATE ROLE chief_release_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
  END IF;
END
$$;

GRANT USAGE ON SCHEMA chief_release TO chief_release_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA chief_release TO chief_release_app;
ALTER DEFAULT PRIVILEGES FOR ROLE chief_release_ddl IN SCHEMA chief_release
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO chief_release_app;
