"""Command line: `uv run readiness <command> --athlete me`."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime

import httpx
from dotenv import load_dotenv

from readiness.config import RecoverySourceKind, Settings, load_athletes
from readiness.sources.whoop import (
    AuthorizationRequired,
    TokenStore,
    WhoopAuth,
    WhoopClient,
    WhoopError,
    WhoopIngest,
)
from readiness.storage.db import Database


def _whoop_auth(settings: Settings, athlete_id: str, http: httpx.Client) -> WhoopAuth:
    if not (settings.whoop_client_id and settings.whoop_client_secret):
        sys.exit("Set READINESS_WHOOP_CLIENT_ID and READINESS_WHOOP_CLIENT_SECRET in .env")
    return WhoopAuth(
        client_id=settings.whoop_client_id.get_secret_value(),
        client_secret=settings.whoop_client_secret.get_secret_value(),
        redirect_uri=settings.whoop_redirect_uri,
        store=TokenStore.for_athlete(settings.data_dir, athlete_id),
        http=http,
    )


def cmd_whoop_auth(settings: Settings, args: argparse.Namespace) -> int:
    """Interactive by default. --start / --finish split it for non-interactive shells;
    the pending state is kept in a 0600 file next to the token."""
    with httpx.Client(timeout=30) as http:
        auth = _whoop_auth(settings, args.athlete, http)
        state_file = auth.store.path.with_suffix(".state")
        if args.finish:
            if not state_file.exists():
                sys.exit("No pending authorisation: run with --start first.")
            state, redirected = state_file.read_text().strip(), args.finish
        else:
            state = auth.new_state()
            print("1. Open this URL, log in to WHOOP and approve access:\n")
            print("   " + auth.authorization_url(state) + "\n")
            print(f"2. You are sent to {settings.whoop_redirect_uri} (the page may not load).")
            print("   Copy the full address from the browser bar.\n")
            if args.start:
                state_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(state_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as fh:
                    fh.write(state)
                print(
                    "3. Then run: readiness whoop-auth --athlete "
                    f"{args.athlete} --finish '<redirected URL>'"
                )
                return 0
            redirected = input("Redirected URL: ")
        try:
            token = auth.exchange_code(auth.code_from_redirect(redirected, state))
        except WhoopError as exc:
            print(f"Failed: {exc}", file=sys.stderr)
            return 1
        finally:
            if args.finish:
                state_file.unlink(missing_ok=True)  # one attempt per state
        if not token.refresh_token:
            print("Warning: no refresh token returned; check the offline scope.", file=sys.stderr)
        print(f"Authorised. Token stored at {auth.store.path} ({token}).")
        return 0


def cmd_whoop_sync(settings: Settings, args: argparse.Namespace) -> int:
    athlete = load_athletes(settings.athletes_file).get(args.athlete)
    if athlete.recovery_source is not RecoverySourceKind.WHOOP:
        print(f"Athlete {athlete.id} has no WHOOP configured; nothing to do.")
        return 0
    since = datetime.fromisoformat(args.since).replace(tzinfo=UTC) if args.since else None
    with httpx.Client(timeout=30) as http, Database(settings.data_dir / "readiness.duckdb") as db:
        auth = _whoop_auth(settings, athlete.id, http)
        ingest = WhoopIngest(db, WhoopClient(auth, http), athlete.id, athlete.tz)
        try:
            counts = ingest.sync(since=since, backfill_days=args.backfill_days)
        except AuthorizationRequired as exc:
            print(
                f"{exc}. Run: uv run readiness whoop-auth --athlete {athlete.id}", file=sys.stderr
            )
            return 2
        except WhoopError as exc:
            print(f"WHOOP sync failed: {exc}", file=sys.stderr)
            return 1
        for resource, n in counts.items():
            total = db.count(f"whoop_{resource}", athlete.id)
            print(f"{resource:9s} fetched {n:4d}  stored {total:5d}")
    return 0


def cmd_tp_sync(settings: Settings, args: argparse.Namespace) -> int:
    from pathlib import Path

    from readiness.config import PlanSourceKind
    from readiness.sources import trainingpeaks as tp

    athlete = load_athletes(settings.athletes_file).get(args.athlete)
    if athlete.plan_source is not PlanSourceKind.TRAININGPEAKS_ICS:
        print(f"Athlete {athlete.id} has no TrainingPeaks feed configured; nothing to do.")
        return 0
    if args.file:
        ics = Path(args.file).read_bytes()
    else:
        url = athlete.secret("tp_ics_url")
        if url is None:
            sys.exit(f"Set READINESS_ATHLETE_{athlete.id.upper()}__TP_ICS_URL in .env")
        try:
            with httpx.Client(timeout=30) as http:
                ics = tp.fetch_feed(url.get_secret_value(), http)
        except tp.FeedError as exc:
            print(f"TrainingPeaks sync failed: {exc}", file=sys.stderr)
            return 1
    with Database(settings.data_dir / "readiness.duckdb") as db:
        try:
            res = tp.store_feed(db, athlete.id, ics, athlete.tz)
        except tp.FeedError as exc:
            print(f"TrainingPeaks sync failed: {exc}", file=sys.stderr)
            return 1
        print(
            f"{res.seen} events in feed: {len(res.added)} added, {len(res.moved)} moved, "
            f"{len(res.changed)} changed, {len(res.removed)} removed, "
            f"{len(res.restored)} restored"
        )
        if args.show:
            lo, hi = tp.window(res.as_of)
            for s_ in tp.TrainingPeaksPlanSource(db).fetch(athlete.id, lo, hi):
                dur = f"{s_.duration_min:4.0f}m" if s_.duration_min else "    -"
                kind = " · ".join([s_.intensity_est.value, *s_.tags])
                print(f"{s_.date}  {dur}  {kind:15s}  {s_.title}")
    return 0


def cmd_status(settings: Settings, args: argparse.Namespace) -> int:
    from datetime import date, timedelta

    from readiness.config import load_rules
    from readiness.model.rules import evaluate
    from readiness.sources.whoop import WhoopRecoverySource

    athlete = load_athletes(settings.athletes_file).get(args.athlete)
    rules = load_rules(settings.rules_file)
    as_of = date.fromisoformat(args.date) if args.date else datetime.now(athlete.tz).date()
    lookback = timedelta(days=rules.history.baseline_days + rules.history.recent_days + 3)
    has_source = athlete.recovery_source is RecoverySourceKind.WHOOP
    with Database(settings.data_dir / "readiness.duckdb") as db:
        days = (
            WhoopRecoverySource(db).fetch(athlete.id, as_of - lookback, as_of) if has_source else []
        )
        r = evaluate(athlete.id, as_of, days, rules, athlete.sleep_need_hours, has_source)
        db.upsert("daily_readiness", [{**r.to_row(), "computed_at": datetime.now(UTC)}])
    print(f"{r.date}  {r.status.value.upper()}  (rules {r.rule_version})")
    for reason in r.reasons:
        print(f"  [{reason.level.value:7s}] {reason.text}")
    return 0


def cmd_dashboard(settings: Settings, args: argparse.Namespace) -> int:
    import subprocess
    from pathlib import Path

    script = Path(__file__).parent / "app" / "dashboard.py"
    cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(script),
        "--server.address",
        "127.0.0.1",  # private: reach it via Tailscale or SSH tunnel
        "--server.port",
        str(args.port),
        "--server.headless",
        "true",
        "--client.toolbarMode",
        "minimal",
        "--browser.gatherUsageStats",
        "false",
        "--",
        "--athlete",
        args.athlete,
    ]
    if args.fixtures:
        cmd.append("--fixtures")
    if args.date:
        cmd += ["--date", args.date]
    return subprocess.call(cmd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="readiness")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("whoop-auth", help="authorise WHOOP access (once per athlete)")
    p.add_argument("--athlete", required=True)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--start", action="store_true", help="print the URL and exit")
    g.add_argument("--finish", metavar="URL", help="complete with the redirected URL")
    p.set_defaults(func=cmd_whoop_auth)

    p = sub.add_parser("whoop-sync", help="backfill or incrementally load WHOOP data")
    p.add_argument("--athlete", required=True)
    p.add_argument(
        "--backfill-days",
        type=int,
        default=120,
        help="history to load on the first run (default 120)",
    )
    p.add_argument("--since", help="reload from this UTC date, e.g. 2026-09-01")
    p.set_defaults(func=cmd_whoop_sync)

    p = sub.add_parser("tp-sync", help="load the TrainingPeaks calendar feed")
    p.add_argument("--athlete", required=True)
    p.add_argument("--file", help="read a saved .ics file instead of the feed URL")
    p.add_argument("--show", action="store_true", help="list sessions in the feed window")
    p.set_defaults(func=cmd_tp_sync)

    p = sub.add_parser("status", help="compute and store today's readiness status")
    p.add_argument("--athlete", required=True)
    p.add_argument("--date", help="evaluate another day, e.g. 2026-11-28")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("dashboard", help="open the dashboard on http://127.0.0.1:8501")
    p.add_argument("--athlete", default="me")
    p.add_argument("--fixtures", action="store_true", help="use synthetic data")
    p.add_argument("--date", help="show another day, e.g. 2026-11-28")
    p.add_argument("--port", type=int, default=8501)
    p.set_defaults(func=cmd_dashboard)

    args = parser.parse_args(argv)
    # Per-athlete secrets are read from the environment; make .env visible there
    # too. Variables already set in the real environment win.
    load_dotenv(".env", override=False)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full request URLs at INFO; keep it quiet so tokens and codes never land in logs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return args.func(Settings(), args)


if __name__ == "__main__":
    raise SystemExit(main())
