#!/usr/bin/env bash
# Run import_vehicle_registration_certificate_from_csv.py with a Python that has psycopg2 (Nix-friendly).
# Usage:
#   ./run-import-vrc-csv.sh --csv /path/to/query_result....csv
#   PGHOST=localhost PGPORT=5434 PGDATABASE=atlas_dev PGUSER=... ./run-import-vrc-csv.sh ...

set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v nix-shell &>/dev/null; then
  exec nix-shell -p 'python3.withPackages (ps: with ps; [ psycopg2 ])' --run \
    "python3 \"$SCRIPT_DIR/import_vehicle_registration_certificate_from_csv.py\" $*"
fi

echo "nix-shell not found; use a venv: python3 -m venv .vrc-import-venv && source .vrc-import-venv/bin/activate && pip install -r \"$SCRIPT_DIR/requirements-vrc-import.txt\"" >&2
exit 1
