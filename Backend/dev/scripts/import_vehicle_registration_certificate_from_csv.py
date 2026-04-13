#!/usr/bin/env python3
"""
Load a VRC export CSV into atlas_driver_offer_bpp.vehicle_registration_certificate.

Default connection matches local dev:
  PGHOST=localhost PGPORT=5434 PGDATABASE=atlas_dev PGUSER=... PGPASSWORD=...

Usage (pick one — Nix PEP 668 blocks ``pip install`` into the system Python):

1) **Wrapper** (uses ``python3.withPackages`` so ``import psycopg2`` actually works):

     ./run-import-vrc-csv.sh --csv /path/to/query_result....csv

   Or Classic bash:

     nix-shell -p 'python3.withPackages (ps: with ps; [ psycopg2 ])' --run \\
       'python3 import_vehicle_registration_certificate_from_csv.py --csv ...'

   Do *not* use ``nix shell nixpkgs#python3 nixpkgs#python3Packages.psycopg2`` — that does not
   install psycopg2 into that Python interpreter.

2) **Local venv** (writes only under your project dir):

     python3 -m venv .vrc-import-venv
     source .vrc-import-venv/bin/activate
     pip install -r requirements-vrc-import.txt
     python import_vehicle_registration_certificate_from_csv.py --csv ...

Optional:
  --dry-run     Parse and print first row only, no DB writes
  --on-conflict skip   | update   (default: skip = ON CONFLICT DO NOTHING)

IMPORTANT
---------
* "Certificate Number Hash" in many exports is Java garbage (e.g. [B@47d5a1bd), not bytea.
  For rows where the hash is invalid, this script sets certificate_number_hash to
  digest(upper(trim(unencrypted_certificate_number)), 'sha256') in PostgreSQL via
  a placeholder insert then UPDATE, OR computes SHA256 in Python — **this will NOT
  match production NammaYatri DbHash / getDbHash**. Use only for local/dev fixtures,
  or re-export real hashes from Postgres: encode(certificate_number_hash, 'hex').

* Empty document_image_id is NOT NULL in DB — empty cells become a sentinel UUID
  (configurable via --placeholder-image-id).

* Date/time strings like "July 11, 2026, 00:00" are parsed as naive local and sent as timestamptz.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import sys
from pathlib import Path
from datetime import date, datetime
from typing import Any, Optional

try:
    import psycopg2
    from psycopg2.extras import execute_batch
except ImportError:
    print(
        "psycopg2 is required.\n"
        "  Nix: ./run-import-vrc-csv.sh ...  OR\n"
        "       nix-shell -p 'python3.withPackages (ps: with ps; [ psycopg2 ])' --run 'python3 ...'\n"
        "  (nix shell nixpkgs#python3 + python3Packages.psycopg2 does NOT bundle them.)\n"
        "  Venv: python3 -m venv .vrc-import-venv && pip install -r requirements-vrc-import.txt",
        file=sys.stderr,
    )
    sys.exit(1)


def env_or(name: str, default: str) -> str:
    return os.environ.get(name, default)


def parse_timestamp(s: str) -> Optional[datetime]:
    s = (s or "").strip().strip('"')
    if not s or s.lower() == "null":
        return None
    for fmt in ("%B %d, %Y, %H:%M", "%b %d, %Y, %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"Unparsed timestamp: {s!r}")


def parse_date_only(s: str) -> Optional[date]:
    s = (s or "").strip().strip('"')
    if not s or s.lower() == "null":
        return None
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_bool(s: str) -> Optional[bool]:
    s = (s or "").strip().strip('"').lower()
    if not s or s == "null":
        return None
    if s in ("true", "t", "1", "yes"):
        return True
    if s in ("false", "f", "0", "no"):
        return False
    return None


def parse_int(s: str) -> Optional[int]:
    s = (s or "").strip().strip('"')
    if not s or s.lower() == "null":
        return None
    return int(float(s))


def parse_float(s: str) -> Optional[float]:
    s = (s or "").strip().strip('"')
    if not s or s.lower() == "null":
        return None
    return float(s)


def parse_failed_rules(s: str) -> list[str]:
    s = (s or "").strip()
    if not s or s == "[]":
        return []
    # Best-effort: leave as single element if not standard
    return [s]


def is_invalid_export_hash(h: str) -> bool:
    h = (h or "").strip()
    return not h or h.startswith("[B@") or h.lower() == "null"


def sha256_bytes_for_dev_rc(unencrypted: str) -> bytes:
    """Dev-only stand-in for certificate_number_hash — NOT production DbHash."""
    normalized = (unencrypted or "").strip().upper().encode("utf-8")
    return hashlib.sha256(normalized).digest()


def row_to_record(
    row: dict[str, str],
    placeholder_image_id: str,
) -> dict[str, Any]:
    cert_hash_raw = row.get("Certificate Number Hash", "").strip()
    unenc = row.get("Unencrypted Certificate Number", "").strip().strip('"')

    if is_invalid_export_hash(cert_hash_raw):
        cert_hash = sha256_bytes_for_dev_rc(unenc)
    else:
        # assume hex from a proper SQL export
        h = cert_hash_raw.replace(" ", "")
        if len(h) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in h):
            cert_hash = bytes.fromhex(h)
        else:
            cert_hash = sha256_bytes_for_dev_rc(unenc)

    doc_img = row.get("Document Image ID", "").strip().strip('"')
    if not doc_img or doc_img.lower() == "null":
        doc_img = placeholder_image_id

    return {
        "id": row["ID"].strip().strip('"'),
        "certificate_number_encrypted": row.get("Certificate Number Encrypted", "").strip().strip('"'),
        "certificate_number_hash": cert_hash,
        "document_image_id": doc_img,
        "fitness_expiry": parse_timestamp(row.get("Fitness Expiry", "")),
        "fleet_owner_id": (row.get("Fleet Owner ID") or "").strip().strip('"') or None,
        "insurance_validity": parse_timestamp(row.get("Insurance Validity", "")),
        "manufacturer_model": (row.get("Manufacturer Model") or "").strip().strip('"') or None,
        "permit_expiry": parse_timestamp(row.get("Permit Expiry", "")),
        "puc_expiry": parse_timestamp(row.get("Puc Expiry", "")),
        "review_required": parse_bool(row.get("Review Required", "")),
        "reviewed_at": parse_timestamp(row.get("Reviewed At", "")),
        "vehicle_capacity": parse_int(row.get("Vehicle Capacity", "")),
        "vehicle_class": (row.get("Vehicle Class") or "").strip().strip('"') or None,
        "vehicle_color": (row.get("Vehicle Color") or "").strip().strip('"') or None,
        "vehicle_energy_type": (row.get("Vehicle Energy Type") or "").strip().strip('"') or None,
        "vehicle_manufacturer": (row.get("Vehicle Manufacturer") or "").strip().strip('"') or None,
        "vehicle_model": (row.get("Vehicle Model") or "").strip().strip('"') or None,
        "vehicle_variant": (row.get("Vehicle Variant") or "").strip().strip('"') or None,
        "verification_status": row.get("Verification Status", "VALID").strip().strip('"'),
        "merchant_id": (row.get("Merchant ID") or "").strip().strip('"') or None,
        "merchant_operating_city_id": (row.get("Merchant Operating City ID") or "").strip().strip('"') or None,
        "created_at": parse_timestamp(row.get("Created At", "")),
        "updated_at": parse_timestamp(row.get("Updated At", "")),
        "failed_rules": parse_failed_rules(row.get("Failed Rules", "")),
        "vehicle_rating": parse_float(row.get("Vehicle Rating", "")),
        "luggage_capacity": parse_int(row.get("Luggage Capacity", "")),
        "air_conditioned": parse_bool(row.get("Air Conditioned", "")),
        "user_passed_vehicle_category": (row.get("User Passed Vehicle Category") or "").strip().strip('"') or None,
        "vehicle_seat_belts": parse_int(row.get("Vehicle Seat Belts", "")),
        "vehicle_doors": parse_int(row.get("Vehicle Doors", "")),
        "vehicle_model_year": parse_int(row.get("Vehicle Model Year", "")),
        "date_of_registration": parse_timestamp(row.get("Date Of Registration", "")),
        "ventilator": parse_bool(row.get("Ventilator", "")),
        "oxygen": parse_bool(row.get("Oxygen", "")),
        "reject_reason": (row.get("Reject Reason") or "").strip().strip('"') or None,
        "m_y_manufacturing": parse_date_only(row.get("M Y Manufacturing", "")),
        "unencrypted_certificate_number": unenc or None,
        "approved": parse_bool(row.get("Approved", "")),
        "vehicle_image_id": (row.get("Vehicle Image ID") or "").strip().strip('"') or None,
    }


INSERT_SQL = """
INSERT INTO atlas_driver_offer_bpp.vehicle_registration_certificate (
  id, certificate_number_encrypted, certificate_number_hash, document_image_id,
  fitness_expiry, fleet_owner_id, insurance_validity, manufacturer_model,
  permit_expiry, puc_expiry, review_required, reviewed_at, vehicle_capacity,
  vehicle_class, vehicle_color, vehicle_energy_type, vehicle_manufacturer,
  vehicle_model, vehicle_variant, verification_status, merchant_id,
  merchant_operating_city_id, created_at, updated_at, failed_rules,
  vehicle_rating, luggage_capacity, air_conditioned, user_passed_vehicle_category,
  vehicle_seat_belts, vehicle_doors, vehicle_model_year, date_of_registration,
  ventilator, oxygen, reject_reason, m_y_manufacturing,
  unencrypted_certificate_number, approved, vehicle_image_id
) VALUES (
  %(id)s, %(certificate_number_encrypted)s, %(certificate_number_hash)s, %(document_image_id)s,
  %(fitness_expiry)s, %(fleet_owner_id)s, %(insurance_validity)s, %(manufacturer_model)s,
  %(permit_expiry)s, %(puc_expiry)s, %(review_required)s, %(reviewed_at)s, %(vehicle_capacity)s,
  %(vehicle_class)s, %(vehicle_color)s, %(vehicle_energy_type)s, %(vehicle_manufacturer)s,
  %(vehicle_model)s, %(vehicle_variant)s, %(verification_status)s, %(merchant_id)s,
  %(merchant_operating_city_id)s, %(created_at)s, %(updated_at)s, %(failed_rules)s,
  %(vehicle_rating)s, %(luggage_capacity)s, %(air_conditioned)s, %(user_passed_vehicle_category)s,
  %(vehicle_seat_belts)s, %(vehicle_doors)s, %(vehicle_model_year)s, %(date_of_registration)s,
  %(ventilator)s, %(oxygen)s, %(reject_reason)s, %(m_y_manufacturing)s,
  %(unencrypted_certificate_number)s, %(approved)s, %(vehicle_image_id)s
)"""

UPSERT_SUFFIX_SKIP = " ON CONFLICT (id) DO NOTHING"
UPSERT_SUFFIX_UPDATE = """ ON CONFLICT (id) DO UPDATE SET
  certificate_number_encrypted = EXCLUDED.certificate_number_encrypted,
  certificate_number_hash = EXCLUDED.certificate_number_hash,
  document_image_id = EXCLUDED.document_image_id,
  updated_at = EXCLUDED.updated_at
"""


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--csv", required=True, help="Path to query_result CSV")
    p.add_argument("--host", default=env_or("PGHOST", "localhost"))
    p.add_argument("--port", default=env_or("PGPORT", "5434"))
    p.add_argument("--dbname", default=env_or("PGDATABASE", "atlas_dev"))
    p.add_argument("--user", default=env_or("PGUSER", os.environ.get("USER", "postgres")))
    p.add_argument("--password", default=env_or("PGPASSWORD", ""))
    p.add_argument(
        "--placeholder-image-id",
        default="00000000-0000-0000-0000-000000000001",
        help="Used when Document Image ID is empty (NOT NULL column)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--on-conflict",
        choices=("skip", "update"),
        default="skip",
        help="skip = DO NOTHING; update = minimal upsert on id conflict",
    )
    args = p.parse_args()

    csv_path = Path(args.csv).expanduser()
    if not csv_path.is_file():
        print(
            f"CSV not found: {csv_path}\n"
            f"  (argument was {args.csv!r}; check spelling and that you used your real home path, e.g. ~/Downloads/...)",
            file=sys.stderr,
        )
        sys.exit(1)

    insert_stmt = INSERT_SQL + (
        UPSERT_SUFFIX_SKIP if args.on_conflict == "skip" else UPSERT_SUFFIX_UPDATE
    )

    conn_kw = {
        "host": args.host,
        "port": args.port,
        "dbname": args.dbname,
        "user": args.user,
    }
    if args.password:
        conn_kw["password"] = args.password

    records: list[dict[str, Any]] = []
    with open(csv_path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader):
            try:
                rec = row_to_record(row, args.placeholder_image_id)
                if rec["fitness_expiry"] is None:
                    raise ValueError("fitness_expiry required")
                if rec["created_at"] is None:
                    raise ValueError("created_at required")
                if rec["updated_at"] is None:
                    raise ValueError("updated_at required")
                records.append(rec)
            except Exception as e:
                print(f"Row {i + 2}: {e}", file=sys.stderr)
                raise

    print(f"Parsed {len(records)} rows from {csv_path!s}")
    if args.dry_run:
        print("Dry run — first record keys:", list(records[0].keys()))
        return

    with psycopg2.connect(**conn_kw) as conn:
        with conn.cursor() as cur:
            execute_batch(cur, insert_stmt, records, page_size=200)
        conn.commit()
    print(f"Inserted/updated {len(records)} rows into atlas_driver_offer_bpp.vehicle_registration_certificate")


if __name__ == "__main__":
    main()
