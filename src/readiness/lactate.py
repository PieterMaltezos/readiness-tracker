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
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from readiness.config import Athlete
from readiness.storage.db import Database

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
    return out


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
    header = ["Date", "Athlete", "Session", "Block", "Power (W)", "Lactate (mmol/L)"]
    header += ["Measurement", "Comment", "Commented", "Check", "Activity"]
    sheet(
        ws,
        header,
        [
            [r.date, r.athlete, r.session, r.block, r.power_w, r.mmol, r.measurement]
            + [r.comment, r.commented_at, r.check, ACTIVITY_URL.format(r.activity_id)]
            for r in rs
        ],
        [12, 16, 28, 7, 10, 16, 12, 40, 17, 24, 40],
    )
    for row in ws.iter_rows(min_row=2):
        row[0].number_format = "yyyy-mm-dd"
        row[5].number_format = "0.0"
        row[8].number_format = "yyyy-mm-dd hh:mm"
        row[10].hyperlink = row[10].value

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
        ["Check column: outside 0.3–25 mmol/L, doubted by the athlete, or not readable."],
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
