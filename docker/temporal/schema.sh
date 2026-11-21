#!/bin/sh
# Creates or upgrades Temporal's two schemas, each as the role that owns its database
# (docker/postgres/init.sh). Safe on every start: setup-schema -v 0.0 only adds the version tables
# and update-schema applies just the versions a database is missing. Runs in admin-tools (busybox);
# temporal-sql-tool reads the password from SQL_PASSWORD, never from argv.
set -eu

schemas=/etc/temporal/schema/postgresql/v12
export SQL_PLUGIN=postgres12 SQL_HOST=postgres SQL_PORT=5432

migrate() {  # database (also its role), password, versioned schema directory
  SQL_DATABASE=$1 SQL_USER=$1 SQL_PASSWORD=$2 temporal-sql-tool setup-schema -v 0.0
  SQL_DATABASE=$1 SQL_USER=$1 SQL_PASSWORD=$2 temporal-sql-tool update-schema -d "$3"
}

migrate temporal "$TEMPORAL_DB_PASSWORD" "$schemas/temporal/versioned"
migrate temporal_visibility "$TEMPORAL_VISIBILITY_DB_PASSWORD" "$schemas/visibility/versioned"
