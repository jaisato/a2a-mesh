#!/usr/bin/env bash
# Runs once, on an empty data volume (docker-entrypoint-initdb.d): one login role per service with
# its own password, owning one database that no other role may connect to. No role gets SUPERUSER,
# CREATEDB or CREATEROLE. psql reads each password from the environment (\getenv), so it never
# appears in argv or in the output.
set -euo pipefail

for service in temporal:TEMPORAL_DB_PASSWORD temporal_visibility:TEMPORAL_VISIBILITY_DB_PASSWORD \
  mesh_diagnosis:MESH_DIAGNOSIS_DB_PASSWORD; do
  name=${service%%:*}
  password_var=${service#*:}
  [[ -n ${!password_var:-} ]] || { echo "$password_var is empty: run make bootstrap." >&2; exit 1; }
  psql --no-psqlrc --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    --set name="$name" --set password_var="$password_var" <<'SQL'
\getenv password :password_var
CREATE ROLE :"name" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD :'password';
CREATE DATABASE :"name" OWNER :"name";
REVOKE ALL ON DATABASE :"name" FROM PUBLIC;
SQL
done

# PUBLIC may connect to the maintenance databases by default; only the superuser needs them.
psql --no-psqlrc --set ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  --command 'REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;'
