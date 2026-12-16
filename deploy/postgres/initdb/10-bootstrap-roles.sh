#!/usr/bin/env bash
# Run once by the postgres image on a new volume, and again by hand through
# docker compose exec. The login roles share one password.
set -euo pipefail

# The image's entrypoint sets POSTGRES_USER for initdb only. Its default is postgres.
psql --no-psqlrc --username "${POSTGRES_USER:-postgres}" --dbname postgres \
    --set migrator_password="$PORTLED_DB_PASSWORD" \
    --set api_password="$PORTLED_DB_PASSWORD" \
    --file /opt/portled/bootstrap-roles.sql
