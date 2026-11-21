#!/usr/bin/env bash
# Run by the one-shot postgres-init service on every `make up`, against the running server as its
# superuser (PGHOST, PGUSER, PGPASSWORD): one login role per service with its own password, owning
# one database that no other role may connect to. Idempotent, so a volume created before a service
# existed (mesh_comms and mesh_ops arrived with PR 7) gets its role on the next `up`, and every
# password follows .env.local. No role gets SUPERUSER, CREATEDB or CREATEROLE. psql reads each
# password from the environment (\getenv), so it never appears in argv or in the output.
set -euo pipefail

for service in temporal:TEMPORAL_DB_PASSWORD temporal_visibility:TEMPORAL_VISIBILITY_DB_PASSWORD \
  mesh_diagnosis:MESH_DIAGNOSIS_DB_PASSWORD mesh_comms:MESH_COMMS_DB_PASSWORD \
  mesh_ops:MESH_OPS_DB_PASSWORD keycloak:KEYCLOAK_DB_PASSWORD \
  mesh_console:MESH_CONSOLE_DB_PASSWORD; do
  name=${service%%:*}
  password_var=${service#*:}
  [[ -n ${!password_var:-} ]] || { echo "$password_var is empty: run make bootstrap." >&2; exit 1; }
  psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 --dbname postgres \
    --set name="$name" --set password_var="$password_var" <<'SQL'
\getenv password :password_var
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION', :'name')
  WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'name') \gexec
SELECT format('ALTER ROLE %I PASSWORD %L', :'name', :'password') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'name', :'name')
  WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'name') \gexec
REVOKE ALL ON DATABASE :"name" FROM PUBLIC;
SQL
done

# PUBLIC may connect to the maintenance databases by default; only the superuser needs them.
psql --no-psqlrc --quiet --set ON_ERROR_STOP=1 --dbname postgres \
  --command 'REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;'
echo "postgres roles and databases ready"
