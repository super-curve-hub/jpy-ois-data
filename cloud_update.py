"""Permission-gated cloud collector; no public API, no data in stdout."""
from __future__ import annotations
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

import requests
import update_jscc as core

LOCK_ID = 740120261207
SCHEMA = """
CREATE SCHEMA IF NOT EXISTS sc_jscc;
REVOKE ALL ON SCHEMA sc_jscc FROM PUBLIC;
CREATE TABLE IF NOT EXISTS sc_jscc.daily (
    valuation_date date PRIMARY KEY,
    payload jsonb NOT NULL CHECK (
        jsonb_typeof(payload) = 'array' AND jsonb_array_length(payload) = 35
    ),
    permission_ref text NOT NULL CHECK (length(permission_ref) BETWEEN 1 AND 200)
);
REVOKE ALL ON TABLE sc_jscc.daily FROM PUBLIC;
"""

def authorize(env):
    # These are deployment controls, not a substitute for obtaining permission.
    core.require(not env.get("GITHUB_ACTIONS") and not env.get("GITHUB_WORKSPACE"),
                 "PUBLIC_CI_LIVE_FORBIDDEN")
    core.require(env.get("SC_JSCC_LIVE") == "enabled", "LIVE_DISABLED")
    ref = env.get("SC_JSCC_PERMISSION_REF", "").strip()
    core.require(0 < len(ref) <= 200, "PERMISSION_NOT_CONFIRMED")
    core.require(env.get("SC_JSCC_DB_PRIVATE_CONFIRMED") == "yes",
                 "PRIVATE_DATABASE_NOT_CONFIRMED")
    dsn = env.get("SC_JSCC_DATABASE_URL", "").strip()
    core.require(bool(dsn), "DATABASE_NOT_CONFIGURED")
    return ref, dsn

def validated_day(rows):
    groups = core.validate_history(rows)
    core.require(len(groups) == 1, "INCOMING_DATE_COUNT")
    return next(iter(groups))

def decide(previous, incoming):
    day = validated_day(incoming)
    if previous is None:
        return "UPDATED"
    last = validated_day(previous)
    core.require(day >= last, "DATE_ROLLBACK")
    diffs = [abs(Decimal(a["rate_pct"]) - Decimal(b["rate_pct"]))
             for a, b in zip(incoming, previous)]
    if day == last:
        core.require(all(x == 0 for x in diffs), "SAME_DAY_REVISION_REVIEW")
        return "UNCHANGED"
    if (day - last).days <= core.MAX_AGE_DAYS:
        core.require(max(diffs) <= core.MAX_MOVE_PCT, "RATE_JUMP_REVIEW")
    return "UPDATED"

def persist_daily(conn, incoming, permission_ref):
    day = validated_day(incoming)
    core.require(0 < len(permission_ref.strip()) <= 200, "PERMISSION_NOT_CONFIRMED")
    # Serialize competing writers and commit one complete curve atomically.
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '10s'")
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    cur.execute(statement)
            cur.execute("SELECT valuation_date, payload FROM sc_jscc.daily "
                        "ORDER BY valuation_date DESC LIMIT 1")
            last = cur.fetchone()
            previous = None
            if last is not None:
                previous = last[1]
                core.require(validated_day(previous) == last[0], "DB_DATE_MISMATCH")
            result = decide(previous, incoming)
            if result == "UPDATED":
                cur.execute("INSERT INTO sc_jscc.daily "
                            "(valuation_date,payload,permission_ref) VALUES (%s,%s::jsonb,%s)",
                            (day, json.dumps(incoming, separators=(",", ":")), permission_ref))
    return result

def check_database_authorization(conn, permission_ref):
    """Check the database's independent enablement gate before any JPX request."""
    with conn.cursor() as cur:
        cur.execute("SELECT live_enabled, permission_ref FROM sc_jscc.control WHERE singleton")
        row = cur.fetchone()
    core.require(row is not None and row[0] is True and row[1] == permission_ref,
                 "DATABASE_LIVE_DISABLED_OR_PERMISSION_MISMATCH")


def fetch_daily(expected, session, clock):
    html = core.fetch(session, core.INDEX, "html")
    url, day = core.discover(html)
    core.check_fresh(day, expected, clock())
    raw = core.fetch(session, url, "pdf")
    observed = clock()
    core.check_fresh(day, expected, observed)
    return core.make_rows(day, core.parse_pdf(raw, day), url, raw, observed)

def main(argv=None, *, env=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--expected-date")
    mode.add_argument("--calendar")
    args = parser.parse_args(argv)
    try:
        ref, dsn = authorize(os.environ if env is None else env)
        clock = lambda: datetime.now(timezone.utc)
        now = clock()
        expected = (core.iso_day(args.expected_date) if args.expected_date else
                    core.expected_from_calendar(args.calendar, now.astimezone(core.JST).date()))
        core.check_fresh(expected, expected, now)
        # Import only after the permission gate. No credentials or data in logs.
        import psycopg
        with psycopg.connect(dsn, connect_timeout=10, autocommit=True) as conn:
            check_database_authorization(conn, ref)
            with requests.Session() as session:
                rows = fetch_daily(expected, session, clock)
            result = persist_daily(conn, rows, ref)
        print(result)
        return 0
    except core.Reject as exc:
        print("REJECTED: " + str(exc), file=sys.stderr)
        return 2
    except Exception:
        print("REJECTED: CLOUD_RUNTIME_ERROR", file=sys.stderr)
        return 3

if __name__ == "__main__":
    sys.exit(main())
