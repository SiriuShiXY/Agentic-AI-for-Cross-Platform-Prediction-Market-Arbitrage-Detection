#!/bin/sh
# `make demo` rebuilds the database from nothing. This refuses to let it delete collected live
# data by accident: it stops when the database holds live scan rounds, unless FORCE=1 is set.
set -eu

[ "${FORCE:-0}" = "1" ] && exit 0
docker volume inspect arb-scanner_pgdata >/dev/null 2>&1 || exit 0  # no database yet: nothing to lose

docker compose up --detach --wait postgres >/dev/null 2>&1
live=$(docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select count(*) from scan_runs where mode = '"'"'LIVE'"'"'"' 2>/dev/null || echo 0)

if [ "${live:-0}" -gt 0 ]; then
  echo "The database holds $live live scan round(s)."
  echo "'make demo' starts from an EMPTY database and would delete them, with every review and episode."
  echo ""
  echo "  keep the data, add or re-check the synthetic sample:   make sample"
  echo "  really start over:                                     make demo FORCE=1"
  exit 1
fi
