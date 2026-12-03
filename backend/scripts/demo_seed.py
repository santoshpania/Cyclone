"""Export one workspace as a demo seed, or import a seed into a fresh database.

    uv run python scripts/demo_seed.py export <workspace_id> <dir>
    uv run python scripts/demo_seed.py import <dir> [--member-user <uuid>]

Uses Postgres COPY (text format), so geometry, arrays and JSONB round-trip exactly. Runs as the
schema owner (MIGRATIONS_DATABASE_URL), which must bypass RLS (local Postgres superuser).

Google Maps Platform terms: the seed contains Places content with `expires_at`. Import refuses a
seed whose Google data has expired; re-record it from a live run instead.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql

from app.settings import get_settings

# Dependency order (parents first).
TABLES = [
    "workspaces", "discovery_profiles", "spatial_zones", "import_jobs", "accounts", "historical_orders",
    "discovery_runs", "source_records", "match_reviews", "api_usage_ledger", "enrichments", "account_pitches",
    "zone_coverage", "coverage_plans", "plan_territories", "route_days", "route_stops",
]


def _where(table: str) -> str:
    return "id = %s" if table == "workspaces" else "workspace_id = %s"


def export(workspace_id: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    with psycopg.connect(get_settings().migrations_database_url) as conn:
        expiry = conn.execute(
            "SELECT min(expires_at) FROM source_records WHERE workspace_id = %s AND source = 'google_places'",
            (workspace_id,),
        ).fetchone()
        for t in TABLES:
            q = sql.SQL("COPY (SELECT * FROM {} WHERE " + _where(t) + ") TO STDOUT").format(sql.Identifier(t))
            data = bytearray()
            with conn.cursor().copy(q, (workspace_id,)) as cp:
                for chunk in cp:
                    data += chunk
            (out / f"{t}.copy").write_bytes(bytes(data))
            counts[t] = data.count(b"\n")
    google_expiry = expiry[0].isoformat() if expiry and expiry[0] else None
    (out / "manifest.json").write_text(json.dumps({
        "workspace_id": workspace_id, "exported_at": datetime.now(UTC).isoformat(), "tables": counts,
        "google_data_expires_at": google_expiry,
        "note": "Contains Google Places content: valid only until google_data_expires_at (Google terms).",
    }, indent=2))
    print(json.dumps(counts))
    if google_expiry:
        print(f"Google-sourced data in this seed expires at {google_expiry}; re-record before then.")


def import_seed(src: Path, member_user: str | None) -> None:
    manifest = json.loads((src / "manifest.json").read_text())
    exp = manifest.get("google_data_expires_at")
    if exp and datetime.fromisoformat(exp) < datetime.now(UTC):
        sys.exit(f"Seed's Google data expired at {exp}; record a new seed from a live run.")
    with psycopg.connect(get_settings().migrations_database_url) as conn:
        for t in TABLES:
            path = src / f"{t}.copy"
            if not path.exists():
                continue
            with conn.cursor().copy(sql.SQL("COPY {} FROM STDIN").format(sql.Identifier(t))) as cp:
                cp.write(path.read_bytes())
        if member_user:
            conn.execute(
                "INSERT INTO workspace_members (workspace_id, user_id, role) VALUES (%s, %s, 'owner') "
                "ON CONFLICT DO NOTHING",
                (manifest["workspace_id"], member_user),
            )
        conn.commit()
    print(f"imported workspace {manifest['workspace_id']}" + (f" for user {member_user}" if member_user else ""))


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("workspace_id")
    e.add_argument("dir", type=Path)
    i = sub.add_parser("import")
    i.add_argument("dir", type=Path)
    i.add_argument("--member-user")
    a = p.parse_args()
    if a.cmd == "export":
        export(a.workspace_id, a.dir)
    else:
        import_seed(a.dir, a.member_user)


if __name__ == "__main__":
    main()
