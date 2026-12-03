# Readiness tracker

Each morning, one view answers four questions:

1. **How recovered am I?** HRV, resting heart rate and sleep against my own baseline.
2. **What has my coach planned?** Today's sessions and the week ahead.
3. **What is the fuelling target?** Carbohydrate, protein and energy for the day.
4. **Is anything worth flagging?** A status (`go`, `caution`, `talk to coach` or
   `insufficient data`) with the reasons behind it.

The tool **advises only**. It never changes planned workouts; the coach owns the
plan. Its only write to an outside service will be its own daily note in the
intervals.icu calendar (phase 6).

Version 1 is for one athlete. The code is multi-athlete from day one (every
record carries `athlete_id`, secrets and tokens are per athlete) so consenting
athletes can be added later through intervals.icu.

## How it works

```
 WHOOP v2 API ──┐                          ┌─> status + reasons ──> dashboard (Streamlit)
 (OAuth)        ├─> DuckDB (raw + tables) ─┤
 TrainingPeaks ─┘    one file, local        └─> daily note in intervals.icu (phase 6)
 .ics feed
```

- **Sources** are read-only. WHOOP comes through its official API (OAuth with a
  refresh token). TrainingPeaks comes through the Premium calendar feed: there is
  no personal API, and no private API is used or reverse engineered.
- **Storage** is one DuckDB file. Every raw response is kept (append only);
  parsed records are upserted, so re-running a sync never creates duplicates.
- **The model** compares the last 7 days with the 60 days before them:
  - HRV as ln(RMSSD), scored as a z-score against the baseline
  - resting heart rate in bpm above the baseline
  - sleep last night and over 3 nights against WHOOP's baseline sleep need
  Thresholds live in `config/rules.yaml`. Each stored status records the rule
  version that produced it.
- **Planned sessions** get an intensity estimate (easy, moderate, hard, unknown)
  from the coach's title: race markers, the highest training zone (Z4 and up is
  hard), % targets, then English and Dutch keywords. Heat sessions carry a
  separate `heat` tag; they are planned load, so they never change the status.
- **Calendar day** is the athlete's local day (Europe/Brussels by default).
  Sleep and recovery belong to the date you wake up.

## Status of the build

| Phase | What | State |
|---|---|---|
| 0 | Project setup, config, fixtures, tests | done |
| 1 | WHOOP ingest | done, verified on real data |
| 2 | TrainingPeaks feed | done, verified on real data |
| 3 | Baselines and status rules | done, verified on real data |
| 4 | Dashboard | done |
| 5 | Nutrition (Hexis), manual entry first | next |
| 6 | Morning job, intervals.icu note, failure email, server, backups | planned |
| 7 | Athletes through intervals.icu | after phase 6 |

## Setup

Requirements: [uv](https://docs.astral.sh/uv/) and git. uv installs Python 3.12.

```bash
git clone https://github.com/PieterMaltezos/readiness-tracker.git
cd readiness-tracker
uv sync
uv run pytest
```

Create your local configuration. Neither file is ever committed.

```bash
cp .env.example .env
cp config/athletes.example.yaml config/athletes.yaml
```

### WHOOP

1. Create an app in the [WHOOP Developer Dashboard](https://developer.whoop.com/).
   Scopes: `read:recovery`, `read:cycles`, `read:sleep`, `read:workout` and
   `offline` (for the refresh token). Profile access is not needed.
2. Register a redirect URL. Nothing has to run there: after approving you only
   copy the address from the browser bar. `http://localhost:8765/callback` works.
3. Put the client ID, client secret and the same redirect URL in `.env`
   (`READINESS_WHOOP_CLIENT_ID`, `READINESS_WHOOP_CLIENT_SECRET`,
   `READINESS_WHOOP_REDIRECT_URI`).
4. Authorise once per athlete, then load the history:

```bash
uv run readiness whoop-auth --athlete me
uv run readiness whoop-sync --athlete me
```

Where no prompt is available, authorise in two steps instead:
`whoop-auth --athlete me --start`, open the URL, then
`whoop-auth --athlete me --finish '<redirected URL>'`.

The first sync loads 120 days. Later syncs re-read the last 7 days so recoveries
scored late are updated in place. `--since 2026-07-01` reloads from a date.

### TrainingPeaks

In TrainingPeaks (Premium): Settings, Calendar sync (iCal). Copy the feed URL into
`.env` as `READINESS_ATHLETE_ME__TP_ICS_URL`. Treat it as a password: anyone with
it can read your calendar. Then:

```bash
uv run readiness tp-sync --athlete me --show
```

The feed covers 5 days back and 14 ahead (races further ahead also appear). Each
sync logs adds, moves, content changes, removals and restores. Removals are only
inferred inside the window, and an empty feed never removes anything.

## Daily use

```bash
uv run readiness whoop-sync --athlete me
uv run readiness tp-sync --athlete me
uv run readiness status --athlete me
uv run readiness dashboard --athlete me
```

The dashboard listens on http://127.0.0.1:8501 only. On the server it will be
reached over Tailscale (or an SSH tunnel), never a public port. Add `--date
2026-11-28` to look at another day, or `--fixtures` to see it with synthetic data.

Phase 6 replaces the first three commands with a scheduled morning job.

## Configuration

| File | Holds | Committed |
|---|---|---|
| `.env` | client ID and secret, feed URLs, paths | no |
| `config/athletes.yaml` | athletes, timezone, which sources each one has | no |
| `config/rules.yaml` | status thresholds and `rule_version` | yes |
| `data/` | database and per-athlete OAuth tokens (mode 0600) | no |

Secrets per athlete use `READINESS_ATHLETE_<ID>__<NAME>`, for example
`READINESS_ATHLETE_ME__TP_ICS_URL`.

Changing a threshold in `rules.yaml`: bump `rule_version` too. Useful settings:

- `history.min_days` (21): fewer scored days gives `insufficient data`
- `hrv.caution_z` / `talk_to_coach_z` (-1 / -2)
- `resting_hr.caution_bpm` / `talk_to_coach_bpm` (+3 / +6)
- `sleep.need_basis`: `baseline` (default) or `total`. WHOOP's total need adds
  sleep debt and recent strain, which double-counts with the 3-night check.
- `status.cautions_to_escalate` (3): this many cautions together means talk to coach

## Privacy

This is health data. Real data stays out of git: `.env`, `config/athletes.yaml`,
`data/` and `*.ics` are ignored, and a test fails if they ever stop being ignored.
Feed URLs, tokens and secrets are never logged or printed. Development uses the
synthetic fixtures in `tests/fixtures/` (regenerate with
`uv run python scripts/make_fixtures.py`). Before adding another athlete: written
consent, the minimum data, deletion on request, and separate access per athlete.

## Development

```bash
uv run pytest                                   # all tests, synthetic data only
uv run ruff check . && uv run ruff format --check .
uv run readiness dashboard --fixtures           # dashboard on fixtures
```

```
src/readiness/
  sources/   whoop.py, trainingpeaks.py, base.py (interfaces)
  storage/   db.py, schema.sql
  model/     baselines.py, rules.py
  app/       dashboard.py, data.py, fixtures.py
  notify/    base.py (intervals.icu note in phase 6)
  cli.py     the `readiness` command
config/      rules.yaml, athletes.example.yaml
tests/       tests and synthetic fixtures
```

## Open questions

- Hexis: can an individual get Partner API access or a data export? Can fuelling
  targets be read back from intervals.icu? Until then targets are entered by hand.
- Which email provider sends job-failure alerts?
- Who can see notes in the intervals.icu calendar (coach, followers)?
- Which EU server provider hosts the morning job?
