"""Lactate readings from athletes' own activity comments, exported to Excel.

Athletes write them as comments on the activity in intervals.icu, for example
"Na blok 2: 1.7" (after block 2: 1.7 mmol/L), one or several per comment. Also
read: other separators ("Na blok 4; 4.8", "Na blok 2. 1.2"), the block's power
("Na blok 1 260 watt: 4.2"), a repeat measurement ("... 2de meting 2.6") and a
plain "lactaat 2.1" or "La: 2.1" without a block. A value the athlete doubts
("twijfel", "niet zeker") is kept with a note. Values outside
0.3 to 25 mmol/L, and comments that look like lactate but cannot be read, are
kept with a note in the Check column instead of being guessed. The workbook is
rebuilt from the local database each time, so it never holds duplicates, and
only the athlete's own comments are read.

Power, heart rate and core temperature per block come from intervals.icu. Its own
list of efforts also holds the warm-up and short bursts, so "block 2" is found by
the block length in the session name ("LT1 - 6 x 20m", "2 x (3 x 20m)"): the
efforts within 15% of that length, in order, and only when there are exactly as
many as planned. Otherwise the block is not guessed and the Check column says so.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from readiness.config import Athlete
from readiness.storage.db import Database

if TYPE_CHECKING:
    import httpx

    from readiness.config import Settings
    from readiness.sources.intervals import IntervalsApi

log = logging.getLogger(__name__)

BLOCK = re.compile(r"(?i)\b(?:na|after|post)\s+(?:blok|block|interval|herhaling|rep)\s*(\d{1,2})")
POWER = re.compile(r"(?i)\b(\d{2,4})\s*(?:w|watt|watts)\b")
REPEAT = re.compile(r"(?i)\b\d\s*(?:de|e|ste|nd|rd|th)\s+(?:meting|measurement)\b")
DECIMAL = re.compile(r"(?<![\d.,])(\d{1,2}[.,]\d{1,2})(?![\d.,]*\d)")
FIRST_INT = re.compile(r"^\s*[:;.=\-]?\s*(\d{1,2})(?![\d.,])")
DOUBT = re.compile(r"(?i)twijfel|niet zeker|onzeker|unsure|not sure|\?")
PLAIN = re.compile(
    r"(?i)\b(?:lactaat|lactate|laktat|lac)\s*[:=]?\s*(\d{1,2}(?:[.,]\d{1,2})?)"
    r"|\bla\s*[:=]?\s*(\d{1,2}[.,]\d{1,2})"
)
HINT = re.compile(r"(?i)\b(?:blok|lactaat|lactate|laktat|mmol)\b")
PLAN = re.compile(
    r"(?i)(?:\b(\d{1,2})\s*[x×]\s*\(\s*)?\b(\d{1,2})\s*[x×]\s*(\d{1,3})\s*(?:min|m|')(?![a-z])"
)
TOLERANCE = 0.15  # an effort counts as a block within 15% of the planned length
REFETCH_DAYS = 3  # intervals of recent activities are read again (they may be edited)
CORE_RANGE = (34.0, 42.0)  # plausible core temperature, °C
LOW, HIGH = 0.3, 25.0
FILE_NAME = "lactate.xlsx"
ACTIVITY_URL = "https://intervals.icu/activities/{}"


def _num(s: str) -> float:
    return float(s.replace(",", "."))


@dataclass
class Parsed:
    block: int | None
    mmol: float
    measurement: int = 1
    power_w: int | None = None
    doubt: bool = False


def parse_lactate(text: str) -> list[Parsed]:
    """Readings in a comment, in the order written."""
    starts = list(BLOCK.finditer(text))
    if not starts:
        return [Parsed(None, _num(a or b)) for a, b in PLAIN.findall(text)]
    out = []
    for i, m in enumerate(starts):
        seg = text[m.end() : starts[i + 1].start() if i + 1 < len(starts) else len(text)]
        power = POWER.search(seg)
        rest = REPEAT.sub(" ", POWER.sub(" ", seg))
        values = [_num(v) for v in DECIMAL.findall(rest)]
        if not values and (first := FIRST_INT.match(rest)):
            values = [_num(first[1])]
        doubt = bool(DOUBT.search(seg))
        for n, v in enumerate(values, start=1):
            out.append(Parsed(int(m[1]), v, n, int(power[1]) if power else None, doubt))
    return out


@dataclass
class LactateReading:
    athlete: str
    date: date
    session: str
    block: int | None
    mmol: float | None
    measurement: int | None
    power_w: int | None
    comment: str
    commented_at: datetime
    activity_id: str
    check: str | None = None
    # from intervals.icu, when the block was found
    measured_w: float | None = None
    hr_bpm: float | None = None
    core_avg_c: float | None = None
    core_end_c: float | None = None
    block_min: float | None = None
    intervals_note: str | None = None
    # kit, from the gear register ("?" = several fitted and none named)
    bike: str | None = None
    wheels: str | None = None
    tyres: str | None = None

    @property
    def power(self) -> float | None:
        return self.measured_w if self.measured_w is not None else self.power_w

    @property
    def notes(self) -> str | None:
        parts = [self.check, self.intervals_note]
        if self.measured_w is None and self.power_w is not None:
            parts.append("power as written")
        return "; ".join(p for p in parts if p) or None


# --- blocks from intervals.icu ----------------------------------------------------------


def planned_blocks(name: str | None) -> tuple[int, int] | None:
    """(number of blocks, minutes each) from a session name, or None."""
    m = PLAN.search(name or "")
    if not m:
        return None
    return int(m[2]) * int(m[1] or 1), int(m[3])


def match_blocks(name: str | None, intervals: list[dict]) -> tuple[tuple[int, int] | None, list]:
    """The planned blocks and the efforts that match them: [] unless exactly as many
    efforts of the planned length as planned blocks."""
    plan = planned_blocks(name)
    if plan is None:
        return None, []
    n, minutes = plan
    target = minutes * 60
    hits = [
        i
        for i in intervals
        if i.get("type") == "WORK"
        and abs((i.get("moving_time") or i.get("elapsed_time") or 0) - target) <= TOLERANCE * target
    ]
    if len(hits) == n + 1:
        hits = _drop_easy_end(hits)
    return plan, hits if len(hits) == n else []


EASY = 0.8  # an extra effort this far below the blocks is the warm-up or cool-down


def _drop_easy_end(hits: list[dict]) -> list[dict]:
    """One effort too many: leave out the first or last one if it is clearly easier
    than the others (below 80% of their median power); otherwise change nothing."""
    from statistics import median

    def watts(i: dict) -> float:
        return i.get("average_watts") or 0

    def easy(i: dict, others: list[dict]) -> bool:
        return watts(i) < EASY * median(watts(o) for o in others)

    first = easy(hits[0], hits[1:])
    last = easy(hits[-1], hits[:-1])
    kept = hits[1:] if first and not last else hits[:-1] if last and not first else hits
    if kept is not hits and any(easy(i, kept) for i in kept):
        return hits  # what is left is not a consistent set of blocks either
    return kept


def core_summary(
    times: list | None, core: list | None, start: int, end: int
) -> tuple[float | None, float | None]:
    """Mean core temperature over samples [start, end) and over the block's last minute."""
    if not core:
        return None, None
    lo, hi = CORE_RANGE

    def mean(idx: range) -> float | None:
        vs = [core[i] for i in idx if i < len(core) and core[i] is not None and lo <= core[i] <= hi]
        return round(sum(vs) / len(vs), 2) if vs else None

    end = min(end, len(core))
    if times and len(times) >= end > start:
        cut = times[end - 1] - 60
        last = range(next((i for i in range(start, end) if times[i] > cut), start), end)
    else:
        last = range(max(start, end - 60), end)
    return mean(range(start, end)), mean(last)


def lactate_activities(db: Database, athlete_id: str) -> list[dict]:
    """Activities with at least one block reading in the athlete's own comments."""
    rows = db.query(
        "SELECT m.activity_id, m.content, a.date, a.name FROM intervals_message m "
        "JOIN intervals_activity a ON a.athlete_id = m.athlete_id "
        "AND a.activity_id = m.activity_id WHERE m.athlete_id = ? AND m.by_athlete",
        [athlete_id],
    )
    seen: dict[str, dict] = {}
    for r in rows:
        if any(p.block is not None for p in parse_lactate(r["content"])):
            seen.setdefault(r["activity_id"], r)
    return list(seen.values())


def fetch_blocks(
    db: Database,
    api: IntervalsApi,
    athlete_id: str,
    today: date,
    now: datetime,
    force: bool = False,
) -> int:
    """Read the intervals (and core temperature, when found) of activities with
    lactate comments. Each activity is read once, again while it is recent or not
    matched, or always with force. Returns the number of activities read."""
    done = {
        r["activity_id"]: r
        for r in db.query(
            "SELECT activity_id, matched FROM lactate_activity WHERE athlete_id = ?", [athlete_id]
        )
    }
    n = 0
    for a in lactate_activities(db, athlete_id):
        aid = a["activity_id"]
        prev = done.get(aid)
        if prev and prev["matched"] and not force and a["date"] < today - timedelta(REFETCH_DAYS):
            continue
        intervals = api.get(f"/activity/{aid}/intervals", "read intervals").get("icu_intervals")
        plan, hits = match_blocks(a["name"], intervals or [])
        blocks = []
        if hits:
            streams = api.get(
                f"/activity/{aid}/streams.json",
                "read core temperature",
                types="time,core_temperature",
            )
            by_type = {s.get("type"): s.get("data") for s in streams if isinstance(s, dict)}
            for b, i in enumerate(hits, start=1):
                avg, end = core_summary(
                    by_type.get("time"),
                    by_type.get("core_temperature"),
                    i.get("start_index") or 0,
                    i.get("end_index") or 0,
                )
                blocks.append(
                    {
                        "athlete_id": athlete_id,
                        "activity_id": aid,
                        "block": b,
                        "minutes": round((i.get("moving_time") or i.get("elapsed_time")) / 60, 1),
                        "power_w": i.get("average_watts"),
                        "hr_bpm": i.get("average_heartrate"),
                        "core_avg_c": avg,
                        "core_end_c": end,
                    }
                )
        found = None
        if plan:
            target = plan[1] * 60
            found = sum(
                1
                for i in intervals or []
                if i.get("type") == "WORK"
                and abs((i.get("moving_time") or i.get("elapsed_time") or 0) - target)
                <= TOLERANCE * target
            )
        db.con.execute(
            "DELETE FROM lactate_block WHERE athlete_id = ? AND activity_id = ?", [athlete_id, aid]
        )
        db.upsert("lactate_block", blocks)
        db.upsert(
            "lactate_activity",
            [
                {
                    "athlete_id": athlete_id,
                    "activity_id": aid,
                    "fetched_at": now,
                    "planned": f"{plan[0]} x {plan[1]} min" if plan else None,
                    "found": found,
                    "matched": bool(blocks),
                }
            ],
        )
        n += 1
    return n


def _attach_blocks(db: Database, ids: dict[str, str], rs: list[LactateReading]) -> None:
    """Fill in power, heart rate and core temperature from stored blocks."""
    by_name = {v: k for k, v in ids.items()}
    acts = {
        (r["athlete_id"], r["activity_id"]): r for r in db.query("SELECT * FROM lactate_activity")
    }
    blocks = {
        (r["athlete_id"], r["activity_id"], r["block"]): r
        for r in db.query("SELECT * FROM lactate_block")
    }
    for r in rs:
        if r.block is None or r.mmol is None:
            continue
        aid = by_name.get(r.athlete)
        act = acts.get((aid, r.activity_id))
        if act is None:
            continue
        if not act["matched"]:
            why = (
                f"planned {act['planned']}, found {act['found']}"
                if act["planned"]
                else "no 'N x M min' in the session name"
            )
            r.intervals_note = f"block not found in intervals.icu ({why})"
            continue
        b = blocks.get((aid, r.activity_id, r.block))
        if b is None:
            r.intervals_note = f"no block {r.block} in {act['planned']}"
            continue
        r.measured_w = b["power_w"]
        r.hr_bpm = b["hr_bpm"]
        r.core_avg_c = b["core_avg_c"]
        r.core_end_c = b["core_end_c"]
        r.block_min = b["minutes"]


def readings(db: Database, athletes: list[Athlete]) -> list[LactateReading]:
    names = {a.id: a.display_name for a in athletes}
    tz = {a.id: a.tz for a in athletes}
    rows = db.query(
        "SELECT m.athlete_id, m.activity_id, m.created_at, m.content, a.date, a.name, a.sport "
        "FROM intervals_message m LEFT JOIN intervals_activity a "
        "ON a.athlete_id = m.athlete_id AND a.activity_id = m.activity_id "
        "WHERE m.by_athlete ORDER BY m.athlete_id, m.created_at, m.message_id"
    )
    out = []
    for r in rows:
        if r["athlete_id"] not in names:
            continue
        text = r["content"]
        pairs = parse_lactate(text)
        if not pairs and not HINT.search(text) and not BLOCK.search(text):
            continue
        day = r["date"] or r["created_at"].astimezone(tz[r["athlete_id"]]).date()
        base = dict(
            athlete=names[r["athlete_id"]],
            date=day,
            session=r["name"] or r["sport"] or "Activity",
            comment=text,
            commented_at=r["created_at"].astimezone(tz[r["athlete_id"]]).replace(tzinfo=None),
            activity_id=r["activity_id"],
        )
        if not pairs:
            out.append(
                LactateReading(
                    block=None,
                    mmol=None,
                    measurement=None,
                    power_w=None,
                    check="no value read",
                    **base,
                )
            )
            continue
        for p in pairs:
            check = None
            if not LOW <= p.mmol <= HIGH:
                check = f"outside {LOW}–{HIGH:.0f} mmol/L"
            elif p.doubt:
                check = "athlete doubts this value"
            out.append(
                LactateReading(
                    block=p.block,
                    mmol=p.mmol,
                    measurement=p.measurement,
                    power_w=p.power_w,
                    check=check,
                    **base,
                )
            )
    out.sort(key=lambda x: (x.athlete, x.date))  # stable: keeps the order written
    _attach_blocks(db, {a.id: a.display_name for a in athletes}, out)
    _attach_kit(db, athletes, out)
    return out


def _attach_kit(db: Database, athletes: list[Athlete], rs: list[LactateReading]) -> None:
    from readiness.model.gear import gear

    g = gear(db, date.today())
    if g is None:
        return
    ids = {a.display_name: a.id for a in athletes}
    for r in rs:
        kit = g.kit(ids.get(r.athlete, ""), r.activity_id)
        if kit is not None:
            r.bike = kit.bike
            r.wheels = kit.parts.get("wheels")
            r.tyres = kit.parts.get("tyres")


# (title, number format, Excel width): the same columns in Excel and the shared sheet
COLUMNS = [
    ("Date", "yyyy-mm-dd", 12),
    ("Athlete", None, 16),
    ("Session", None, 28),
    ("Block", None, 7),
    ("Measurement", None, 12),
    ("Lactate (mmol/L)", "0.0", 15),
    ("Power (W)", "0", 10),
    ("HR (bpm)", "0", 9),
    ("Core temp avg (°C)", "0.00", 17),
    ("Core temp end (°C)", "0.00", 17),
    ("Block (min)", "0", 11),
    ("Bike", None, 18),
    ("Wheels", None, 16),
    ("Tyres", None, 16),
    ("Check", None, 32),
    ("Comment", None, 40),
    ("Activity", None, 40),
    ("Commented", "yyyy-mm-dd hh:mm", 17),
]


def reading_row(r: LactateReading) -> list:
    return [
        r.date,
        r.athlete,
        r.session,
        r.block,
        r.measurement,
        r.mmol,
        r.power,
        r.hr_bpm,
        r.core_avg_c,
        r.core_end_c,
        r.block_min,
        r.bike,
        r.wheels,
        r.tyres,
        r.notes,
        r.comment,
        ACTIVITY_URL.format(r.activity_id),
        r.commented_at,
    ]


def write_workbook(rs: list[LactateReading], path: Path, generated: datetime) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    bold = Font(bold=True)

    def sheet(ws, header: list[str], rows: list[list], widths: list[int]) -> None:
        ws.append(header)
        for c in ws[1]:
            c.font = bold
        for row in rows:
            ws.append(row)
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

    ws = wb.active
    ws.title = "Readings"
    sheet(ws, [c[0] for c in COLUMNS], [reading_row(r) for r in rs], [c[2] for c in COLUMNS])
    for row in ws.iter_rows(min_row=2):
        for cell, (_title, fmt, _w) in zip(row, COLUMNS, strict=True):
            if fmt:
                cell.number_format = fmt
        row[-2].hyperlink = row[-2].value

    # One row per session, a column per block: the usual way to read a lactate test.
    # A repeated measurement shows as the mean; values with a note are left out.
    per: dict[tuple, dict[int, list[float]]] = {}
    for r in rs:
        if r.block is not None and r.mmol is not None and r.check is None:
            key = (r.date, r.athlete, r.session, r.activity_id)
            per.setdefault(key, {}).setdefault(r.block, []).append(r.mmol)
    sessions = {k: {b: sum(v) / len(v) for b, v in bl.items()} for k, bl in per.items()}
    blocks = sorted({b for v in sessions.values() for b in v})
    ps = wb.create_sheet("Per session")
    sheet(
        ps,
        ["Date", "Athlete", "Session", *(f"Block {b}" for b in blocks), "Highest"],
        [
            [d, a, s, *(v.get(b) for b in blocks), max(v.values())]
            for (d, a, s, _id), v in sorted(sessions.items())
        ],
        [12, 16, 28, *(9 for _ in blocks), 9],
    )
    for row in ps.iter_rows(min_row=2):
        row[0].number_format = "yyyy-mm-dd"
        for c in row[3:]:
            c.number_format = "0.0"

    about = wb.create_sheet("About")
    for line in [
        ["Lactate readings from the athletes' own comments on their activities in intervals.icu."],
        ['Read: "Na blok 2: 1.7" (block 2, 1.7 mmol/L), with power ("260 watt") and a repeat'],
        ['("2de meting 2.6") when written; also "lactaat 2.1" or "La: 2.1" without a block.'],
        ["Power, HR and core temperature per block come from intervals.icu: block N is the"],
        ['Nth effort of the length in the session name ("6 x 20m"). When that does not add'],
        ["up, they stay empty (power as written by the athlete, if any)."],
        ["Check column: outside 0.3–25 mmol/L, doubted by the athlete, not readable, or"],
        ["block not found in intervals.icu."],
        ["Per session: a column per block; a repeat shows as the mean; values with a"],
        ["note in Check are left out."],
        ["Rebuilt from the local database by the morning job; edits here are overwritten."],
        [f"Updated {generated:%Y-%m-%d %H:%M}."],
    ]:
        about.append(line)
    about.column_dimensions["A"].width = 100

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".tmp.xlsx")
    wb.save(tmp)
    tmp.replace(path)
    return path


def export(
    db: Database, athletes: list[Athlete], data_dir: Path, generated: datetime
) -> tuple[Path | None, int]:
    """Write data/lactate.xlsx. Skipped while nobody has logged lactate yet."""
    rs = readings(db, athletes)
    path = data_dir / FILE_NAME
    if not rs and not path.exists():
        return None, 0
    return write_workbook(rs, path, generated), len(rs)


# --- shared Google Sheet ----------------------------------------------------------------


def sheet_rows(rs: list[LactateReading]) -> list[list]:
    """Newest session first; within a session, in the order written."""
    ordered = sorted(rs, key=lambda r: (-r.date.toordinal(), r.athlete))
    rows = []
    for r in ordered:
        row = reading_row(r)[:-1]  # no "Commented" timestamp in the shared sheet
        for i in (6, 7):  # power, heart rate: whole numbers
            row[i] = None if row[i] is None else round(row[i])
        if row[10] is not None:
            row[10] = round(row[10], 1)
        rows.append(row)
    return rows


def sheet_columns():
    from readiness.sheets import Column

    return [
        Column(title, None if fmt == "yyyy-mm-dd" else fmt, is_date=fmt == "yyyy-mm-dd")
        for title, fmt, _w in COLUMNS[:-1]
    ]


@dataclass
class Refresh:
    readings: int = 0
    activities_read: int = 0
    workbook: Path | None = None
    sheet_rows: int | None = None  # None: not written (see sheet_skipped)
    sheet_skipped: str | None = None
    errors: list[str] = field(default_factory=list)


def refresh(
    settings: Settings,
    db: Database,
    athletes: list[Athlete],
    http: httpx.Client,
    now: datetime,
    sync_comments: bool = False,
    force: bool = False,
    sheet: bool = True,
    dry_run: bool = False,
) -> Refresh:
    """Comments (optional) -> blocks from intervals.icu -> Excel -> shared sheet.
    Every step that fails is reported and the next still runs."""
    from readiness.sources.intervals import IntervalsApi, IntervalsIngest

    out = Refresh()
    key = settings.intervals_api_key
    icu = [a for a in athletes if a.intervals_id()]
    if key and icu:
        api = IntervalsApi(key.get_secret_value(), http)
        for a in icu:
            try:
                if sync_comments:
                    ing = IntervalsIngest(db, api, a.id, a.intervals_id(), a.tz)
                    ing.sync_activities()
                    ing.sync_messages()
                out.activities_read += fetch_blocks(
                    db, api, a.id, now.astimezone(a.tz).date(), now, force
                )
            except Exception as exc:
                log.exception("lactate blocks for %s failed", a.id)
                out.errors.append(f"{a.display_name}: {exc}")
    try:
        out.workbook, out.readings = export(db, athletes, settings.data_dir, now)
    except Exception as exc:
        log.exception("lactate workbook failed")
        out.errors.append(f"Excel: {exc}")
    if not sheet:
        out.sheet_skipped = "not asked"
        return out
    if not (settings.lactate_sheet_id and settings.google_service_account_file):
        out.sheet_skipped = "no shared sheet set up in .env"
        return out
    rs = readings(db, athletes)
    rows = sheet_rows(rs)
    if dry_run:
        out.sheet_rows, out.sheet_skipped = len(rows), "dry run"
        return out
    from readiness.sheets import ServiceAccount, Sheets, write_table

    try:
        client = Sheets(
            ServiceAccount.from_file(settings.google_service_account_file),
            settings.lactate_sheet_id,
            http,
        )
        tz = athletes[0].tz if athletes else None
        out.sheet_rows = write_table(
            client,
            settings.lactate_sheet_tab,
            sheet_columns(),
            rows,
            note=f"Updated {now.astimezone(tz):%Y-%m-%d %H:%M} by morning-readiness",
        )
    except Exception as exc:
        log.exception("lactate sheet failed")
        out.errors.append(f"Google Sheet: {exc}")
    return out
