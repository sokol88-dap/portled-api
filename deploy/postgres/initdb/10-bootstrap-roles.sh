#!/usr/bin/env bash
# Run once by the postgres image on a new volume. The login roles share one password.
set -euo pipefail

psql --no-psqlrc --username "$POSTGRES_USER" --dbname postgres \
    --set migrator_password="$PORTLED_DB_PASSWORD" \
    --set api_password="$PORTLED_DB_PASSWORD" \
    --set worker_password="$PORTLED_DB_PASSWORD" \
    --file /opt/portled/bootstrap-roles.sql
