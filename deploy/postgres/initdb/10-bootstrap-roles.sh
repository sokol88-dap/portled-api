#!/usr/bin/env bash
# Creates the portled roles and database on a new data volume
# (docs/operations.md#database-roles). The postgres image runs this once, as the
# superuser, before the server accepts connections from the other services.
# deploy/docker/compose.yaml mounts the bootstrap and passes the password in the environment.
# In Compose the three login roles share it (docs/operations.md#environment-variables).
set -euo pipefail

psql --no-psqlrc --username "$POSTGRES_USER" --dbname postgres \
    --set migrator_password="$PORTLED_DB_PASSWORD" \
    --set api_password="$PORTLED_DB_PASSWORD" \
    --set worker_password="$PORTLED_DB_PASSWORD" \
    --file /opt/portled/bootstrap-roles.sql
