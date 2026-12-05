"""Command line: `uv run readiness <command> --athlete me`."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime

import httpx
from dotenv import load_dotenv

from readiness.config import RecoverySourceKind, Settings, load_athletes, load_rules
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

    from readiness.model.rules import evaluate
    from readiness.sources import registry

    athlete = load_athletes(settings.athletes_file).get(args.athlete)
    rules = load_rules(settings.rules_file)
    as_of = date.fromisoformat(args.date) if args.date else datetime.now(athlete.tz).date()
    lookback = timedelta(days=rules.history.baseline_days + rules.history.recent_days + 3)
    has_source = registry.has_recovery(athlete)
    with Database(settings.data_dir / "readiness.duckdb") as db:
        days = registry.recovery_days(db, athlete, as_of - lookback, as_of)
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
    ]
    if args.athlete:
        cmd += ["--athlete", args.athlete]
    if args.fixtures:
        cmd.append("--fixtures")
    if args.date:
        cmd += ["--date", args.date]
    return subprocess.call(cmd)


def _slug(name: str, taken: set[str]) -> str:
    import re

    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:28] or "athlete"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}_{n}", n + 1
    return slug


def cmd_athletes(settings: Settings, args: argparse.Namespace) -> int:
    """List the athletes the intervals.icu key can see; --add puts the missing ones
    in athletes.yaml (intervals.icu for recovery and plan, no note)."""
    import yaml

    from readiness.config import AthletesConfig
    from readiness.sources.intervals import IntervalsApi, IntervalsError

    key = settings.intervals_api_key
    path = settings.athletes_file
    cfg = load_athletes(path) if path.exists() else AthletesConfig(athletes=[])
    own = next((a.intervals_id() for a in cfg.athletes if a.intervals_id()), None)
    own = args.own_id or own
    if key is None or own is None:
        sys.exit("Set READINESS_INTERVALS_API_KEY and your own intervals.icu id (--own-id i123).")
    known = {a.intervals_id(): a for a in cfg.athletes if a.intervals_id()}
    new = []
    with httpx.Client(timeout=30) as http:
        api = IntervalsApi(key.get_secret_value(), http)
        try:
            for icu_id in api.coached_athlete_ids(own):
                if icu_id in known:
                    print(
                        f"  {icu_id}  {known[icu_id].display_name:24s} configured as "
                        f"'{known[icu_id].id}'"
                    )
                    continue
                p = api.profile(icu_id)
                name = p.get("name") or icu_id
                print(f"  {icu_id}  {name:24s} not configured")
                new.append((icu_id, name, p.get("timezone") or settings.timezone))
        except IntervalsError as exc:
            print(f"intervals.icu: {exc}", file=sys.stderr)
            return 1
    if not new:
        print("Every athlete is configured.")
        return 0
    if not args.add:
        print(
            f"\nRun with --add to add {len(new)} athlete(s) to {path}. Only add athletes "
            "who agreed to this."
        )
        return 0
    data = yaml.safe_load(path.read_text()) if path.exists() else None
    data = data or {"athletes": []}
    taken = {a.id for a in cfg.athletes}
    for icu_id, name, tz in new:
        slug = _slug(name, taken)
        taken.add(slug)
        data["athletes"].append(
            {
                "id": slug,
                "display_name": name,
                "timezone": tz,
                "intervals_athlete_id": icu_id,
                "recovery_source": "intervals",
                "plan_source": "intervals",
                "notifier": "none",
                "sleep_need_hours": 8.0,
            }
        )
    AthletesConfig.model_validate(data)  # never write an invalid file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    print(
        f"Added {len(new)} athlete(s) to {path}. The next `readiness morning` loads their history."
    )
    return 0


def cmd_morning(settings: Settings, args: argparse.Namespace) -> int:
    from logging.handlers import RotatingFileHandler

    from readiness.jobs.morning import JobError, MorningJob, single_instance
    from readiness.notify.local import alert_failure, clear_failure

    logs = settings.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    fh = RotatingFileHandler(logs / "morning.log", maxBytes=1_000_000, backupCount=5)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    fh.setLevel(logging.INFO)
    logging.getLogger().addHandler(fh)
    logging.getLogger().setLevel(logging.INFO)
    log = logging.getLogger("readiness.morning")

    try:
        athletes = load_athletes(settings.athletes_file).athletes
        if args.athlete:
            athletes = [a for a in athletes if a.id == args.athlete]
            if not athletes:
                raise JobError(f"unknown athlete {args.athlete}")
        rules = load_rules(settings.rules_file)
        failures: list[str] = []
        results: list[tuple[str, str | None]] = []
        with (
            single_instance(logs / "morning.lock"),
            httpx.Client(timeout=30) as http,
            Database(settings.data_dir / "readiness.duckdb") as db,
        ):
            job = MorningJob(settings, rules, db, http)
            if args.no_wait:
                settings.morning_wait_minutes = 0
            for athlete in athletes:
                run = job.run_athlete(athlete)
                note = f"note {run.note_event_id}" if run.note_event_id else "no note"
                log.info(
                    "%s: %s, %s, waited %.0f min", athlete.id, run.status, note, run.waited_min
                )
                print(f"{athlete.id}: {run.status} ({note}, waited {run.waited_min:.0f} min)")
                failures += [f"{athlete.id}: {e}" for e in run.errors]
                results.append((athlete.display_name, run.status))
            if not args.athlete:
                from readiness.report import ensure_weekly_report

                try:
                    path = ensure_weekly_report(
                        db, athletes, rules, settings.data_dir, datetime.now(UTC)
                    )
                    if path is not None:
                        log.info("weekly report written to %s", path)
                        print(f"weekly report: {path}")
                except Exception as exc:
                    log.exception("weekly report failed")
                    failures.append(f"weekly report: {exc}")
                from readiness.lactate import refresh

                out = refresh(settings, db, athletes, http, datetime.now(UTC))
                log.info(
                    "lactate: %d readings, sheet %s",
                    out.readings,
                    out.sheet_skipped or f"{out.sheet_rows} rows",
                )
                failures += [f"lactate: {e}" for e in out.errors]
                from readiness.gear import refresh as refresh_gear

                gout = refresh_gear(settings, db, athletes, http, datetime.now(UTC))
                log.info("gear: %d items, %d rides read", gout.items, gout.rides_read)
                failures += [f"gear: {e}" for e in gout.errors]
                from readiness.weather import refresh as refresh_weather

                wout = refresh_weather(
                    settings, db, load_athletes(settings.athletes_file), http, datetime.now(UTC)
                )
                log.info("weather: %d places, %d hours", wout.places, wout.hours)
                failures += [f"weather: {e}" for e in wout.errors]
                failures += [f"weather: place not found: {p}" for p in wout.not_found]
        crashed = False
    except Exception as exc:  # anything unexpected still raises an alert
        failures = [f"job: {exc}"]
        crashed = True
        log.exception("morning job crashed")
    if not args.athlete:  # one push per full run, not for single-athlete runs
        failures += _push_morning(settings, results if not crashed else None, len(failures))
    if failures:
        for f in failures:
            log.error(f)
            print(f, file=sys.stderr)
        alert_failure(settings.data_dir, failures)
        return 1
    clear_failure(settings.data_dir)
    return 0


def _push_morning(
    settings: Settings, results: list[tuple[str, str | None]] | None, failed: int
) -> list[str]:
    """Push the result to the phone (ntfy), if set up. Returns a failure line, or []."""
    from readiness.notify import ntfy

    if not ntfy.configured(settings):
        return []
    msg = (
        ntfy.failure_message(failed)
        if results is None
        else ntfy.morning_message(results, failed, settings.ntfy_detail)
    )
    try:
        with httpx.Client() as http:
            ntfy.publish(http, settings, msg)
    except ntfy.NtfyError as exc:
        logging.getLogger("readiness.morning").error("push failed: %s", exc)
        return [str(exc)]
    return []


def cmd_phone(settings: Settings, args: argparse.Namespace) -> int:
    """Serve the dashboard to devices in your tailnet (tailscale serve), never publicly."""
    from readiness import phone

    try:
        cli = phone.find_cli()
        if args.off:
            phone.stop(cli)
            print("The dashboard is no longer served to your tailnet.")
            return 0
        name = phone.tailnet_name(cli)
        phone.serve(cli, args.port)
    except phone.PhoneError as exc:
        print(exc, file=sys.stderr)
        return 1
    url = phone.phone_url(name)
    print(f"\nOn your phone (Tailscale on, same account), open:\n\n  {url}\n")
    print("Then Share → Add to Home Screen (iPhone) or ⋮ → Add to Home screen (Android).")
    print(f"For the push to open it too, set READINESS_DASHBOARD_URL={url} in .env.")
    if not phone.dashboard_listening(args.port):
        print(
            f"\nNothing answers on port {args.port} yet: start `readiness dashboard` "
            "and keep it running (and this computer awake) to use it from your phone."
        )
    return 0


def cmd_ntfy_test(settings: Settings, args: argparse.Namespace) -> int:
    """Send a test push, so the phone can subscribe and check it arrives."""
    from readiness.notify import ntfy

    if not ntfy.configured(settings):
        print("Set READINESS_NTFY_TOPIC in .env first (see README, Phone).", file=sys.stderr)
        return 1
    msg = ntfy.Message("Readiness: test", "If you can read this, the morning push works.")
    try:
        with httpx.Client() as http:
            ntfy.publish(http, settings, msg)
    except ntfy.NtfyError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"Sent a test message through {settings.ntfy_server}.")
    return 0


def cmd_report(settings: Settings, args: argparse.Namespace) -> int:
    from datetime import date

    from readiness.report import last_full_week, write_report

    athletes = load_athletes(settings.athletes_file).athletes
    if args.athlete:
        athletes = [a for a in athletes if a.id == args.athlete]
        if not athletes:
            print(f"unknown athlete {args.athlete}", file=sys.stderr)
            return 2
    tz = athletes[0].tz
    start = date.fromisoformat(args.week) if args.week else last_full_week(datetime.now(tz).date())
    path = settings.data_dir / "readiness.duckdb"
    if not path.exists():
        print(f"No database at {path}. Run `readiness morning` first.", file=sys.stderr)
        return 1
    with Database(path) as db:
        out = write_report(
            db,
            athletes,
            load_rules(settings.rules_file),
            start,
            settings.data_dir,
            datetime.now(tz),
        )
    print(out)
    return 0


def cmd_lactate(settings: Settings, args: argparse.Namespace) -> int:
    """New comments, blocks from intervals.icu, data/lactate.xlsx and the shared sheet."""
    from readiness.lactate import refresh

    athletes = load_athletes(settings.athletes_file).athletes
    path = settings.data_dir / "readiness.duckdb"
    if not path.exists():
        print(f"No database at {path}. Run `readiness morning` first.", file=sys.stderr)
        return 1
    with httpx.Client(timeout=30) as http, Database(path) as db:
        out = refresh(
            settings,
            db,
            athletes,
            http,
            datetime.now(UTC),
            sync_comments=not args.no_sync,
            force=args.force,
            sheet=not args.no_sheet,
            dry_run=args.dry_run,
        )
    print(f"{out.readings} readings; intervals read for {out.activities_read} sessions")
    if out.workbook:
        print(f"Excel: {out.workbook}")
    if out.sheet_rows is not None and out.sheet_skipped is None:
        print(f"Google Sheet: {out.sheet_rows} rows in tab {settings.lactate_sheet_tab!r}")
    elif out.sheet_skipped == "dry run":
        print(f"Google Sheet: dry run, would write {out.sheet_rows} rows; nothing sent")
    elif out.sheet_skipped:
        print(f"Google Sheet: skipped ({out.sheet_skipped})")
    for e in out.errors:
        print(e, file=sys.stderr)
    return 1 if out.errors else 0


def cmd_gear(settings: Settings, args: argparse.Namespace) -> int:
    """Gear from intervals.icu, for the dashboard."""
    from readiness.gear import refresh

    athletes = load_athletes(settings.athletes_file).athletes
    path = settings.data_dir / "readiness.duckdb"
    if not path.exists():
        print(f"No database at {path}. Run `readiness morning` first.", file=sys.stderr)
        return 1
    with httpx.Client(timeout=30) as http, Database(path) as db:
        out = refresh(settings, db, athletes, http, datetime.now(UTC))
    print(f"{out.items} gear items in intervals.icu; {out.rides_read} rides read")
    if out.unregistered:
        print("Bikes on rides that are not on the athlete's Gear page in intervals.icu:")
        for u in out.unregistered:
            print(f"  {u}")
    for e in out.errors:
        print(e, file=sys.stderr)
    return 1 if out.errors else 0


def cmd_weather(settings: Settings, args: argparse.Namespace) -> int:
    """Weather for each athlete's home and their races, from Open-Meteo."""
    from readiness.weather import refresh

    with httpx.Client(timeout=30) as http, Database(settings.data_dir / "readiness.duckdb") as db:
        out = refresh(settings, db, load_athletes(settings.athletes_file), http, datetime.now(UTC))
    print(f"{out.places} places, {out.hours} hours of weather")
    if out.no_home:
        print("No home: set in config/athletes.yaml for: " + ", ".join(out.no_home))
    for p in out.not_found:
        print(f"Place not found by Open-Meteo: {p}", file=sys.stderr)
    for e in out.errors:
        print(e, file=sys.stderr)
    return 1 if out.errors or out.not_found else 0


def cmd_fatigue(settings: Settings, args: argparse.Namespace) -> int:
    """Fatigued power per ride from intervals.icu (the morning job does this too)."""
    from readiness.sources.intervals import IntervalsApi, IntervalsIngest

    if settings.intervals_api_key is None:
        print("INTERVALS_API_KEY is not set in .env", file=sys.stderr)
        return 1
    rules = load_rules(settings.rules_file)
    athletes = [a for a in load_athletes(settings.athletes_file).athletes if a.intervals_id()]
    errors = 0
    with httpx.Client(timeout=60) as http, Database(settings.data_dir / "readiness.duckdb") as db:
        api = IntervalsApi(settings.intervals_api_key.get_secret_value(), http)
        for a in athletes:
            try:
                ing = IntervalsIngest(db, api, a.id, a.intervals_id(), a.tz)
                done, left = ing.sync_fatigue(rules.fatigue.after_kj, args.max_rides)
            except Exception as exc:
                print(f"{a.display_name}: {exc}", file=sys.stderr)
                errors += 1
                continue
            more = f", {left} left: run again" if left else ""
            print(f"{a.display_name}: {done} rides worked out{more}")
    return 1 if errors else 0


def cmd_schedule(settings: Settings, args: argparse.Namespace) -> int:
    from pathlib import Path

    from readiness.jobs import schedule

    repo = Path.cwd().resolve()
    try:
        sf = schedule.build(repo, args.time)
    except ValueError as exc:
        sys.exit(str(exc))
    if args.remove:
        schedule.remove(sf)
        print("Schedule removed.")
        return 0
    if not args.install:
        for path, content in sf.files.items():
            print(f"# {path}\n{content}")
        print("Run again with --install to write these files and activate them.")
        return 0
    schedule.install(sf)
    print(f"Morning job scheduled daily at {args.time}. Logs: {repo / 'data' / 'logs'}")
    return 0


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

    p = sub.add_parser("athletes", help="list (and --add) athletes you coach in intervals.icu")
    p.add_argument("--add", action="store_true", help="add missing athletes to athletes.yaml")
    p.add_argument("--own-id", help="your intervals.icu id, if no athlete in the file has it")
    p.set_defaults(func=cmd_athletes)

    p = sub.add_parser("dashboard", help="open the dashboard on http://127.0.0.1:8501")
    p.add_argument("--athlete", help="open on this athlete (default: team overview)")
    p.add_argument("--fixtures", action="store_true", help="use synthetic data")
    p.add_argument("--date", help="show another day, e.g. 2026-11-28")
    p.add_argument("--port", type=int, default=8501)
    p.set_defaults(func=cmd_dashboard)

    p = sub.add_parser("morning", help="sync, wait for recovery, compute status, publish note")
    p.add_argument("--athlete", help="only this athlete (default: all)")
    p.add_argument("--no-wait", action="store_true", help="do not wait for recovery scoring")
    p.set_defaults(func=cmd_morning)

    p = sub.add_parser("report", help="write the weekly coach report (HTML) to data/reports/")
    p.add_argument("--week", help="any day of the week to report (default: last full week)")
    p.add_argument("--athlete", help="only this athlete (default: all)")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser(
        "lactate", help="refresh lactate from comments: Excel and the shared Google Sheet"
    )
    p.add_argument("--no-sync", action="store_true", help="skip reading new comments first")
    p.add_argument("--no-sheet", action="store_true", help="Excel only, not the Google Sheet")
    p.add_argument("--dry-run", action="store_true", help="count the sheet rows, send nothing")
    p.add_argument("--force", action="store_true", help="read every session's intervals again")
    p.set_defaults(func=cmd_lactate)

    p = sub.add_parser("gear", help="read gear from intervals.icu, for the dashboard")
    p.set_defaults(func=cmd_gear)

    p = sub.add_parser("weather", help="read weather for homes and races from Open-Meteo")
    p.set_defaults(func=cmd_weather)

    p = sub.add_parser("fatigue", help="work out fatigued power per ride from intervals.icu")
    p.add_argument(
        "--max-rides", type=int, default=250, help="power streams to read per athlete (250)"
    )
    p.set_defaults(func=cmd_fatigue)

    p = sub.add_parser("ntfy-test", help="send a test push to your phone through ntfy")
    p.set_defaults(func=cmd_ntfy_test)

    p = sub.add_parser("phone", help="open the dashboard to your phone over Tailscale")
    p.add_argument("--port", type=int, default=8501, help="dashboard port (default 8501)")
    p.add_argument("--off", action="store_true", help="stop serving it to the tailnet")
    p.set_defaults(func=cmd_phone)

    p = sub.add_parser("schedule", help="run the morning job daily on this computer")
    p.add_argument("--time", default="07:00", help="local time, HH:MM (default 07:00)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true", help="write and activate the schedule")
    g.add_argument("--remove", action="store_true", help="deactivate and delete it")
    p.set_defaults(func=cmd_schedule)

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
