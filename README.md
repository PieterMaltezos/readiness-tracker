# Readiness tracker

A morning dashboard for a coach and their athletes. For every athlete it answers:

1. **How recovered are they?** HRV, resting heart rate and sleep against their own
   baseline.
2. **What is planned?** Today's sessions and the week ahead.
3. **How much have they been training?** Fitness, fatigue, form, hours and load.
4. **How are they doing in their own words?** Comments, session feel and RPE,
   sick and injured periods, and what they eat against what they burn.
5. **Is anything worth flagging?** A status (`go`, `caution`, `talk to coach` or
   `insufficient data`) with the reasons behind it.

The team page shows everyone at once, with the athletes to look at first on top.

The design follows the Uno-X Mobility Team Hub (Blue Cat Technical, presented at
Science & Cycling 2024): intervals.icu as the hub for wellness, plans and athlete
input, with a daily rider status on top. This tool covers the parts that fit a
small coaching group; see the build status for what is done and what is next.

Nutrition is left out of version 1: Hexis has no API and already handles fuelling.
The code keeps a `NutritionSource` interface so it can be added later, for
example by reading carbohydrate entries from intervals.icu wellness data.

The tool **advises only**. It never changes planned workouts. Its only possible
write to an outside service is an optional daily note in the intervals.icu
calendar (`notifier: intervals_note`); by default nothing is written.

Athletes come in two ways:

- **Through intervals.icu** (the usual way): athletes who have you as their coach
  in intervals.icu. Their wearable (WHOOP, Garmin, Oura, ...) syncs HRV, resting
  HR and sleep into intervals.icu; their planned workouts live there too. Your
  coach API key reads both. Nothing to set up per athlete.
- **Directly** (WHOOP API + TrainingPeaks feed), as for the first athlete. This
  adds WHOOP's personal sleep need; intervals.icu has none, so sleep is compared
  with `sleep_need_hours` (8 h by default).

## How it works

```
 intervals.icu ─┐ wellness, workouts,       ┌─> status + reasons ─┐
 (coach key)    │ activities                │                     ├─> dashboard
 WHOOP v2 API ──┼─> DuckDB (raw + tables) ──┼─> training load ────┘   (Streamlit)
 TrainingPeaks ─┘    one file, local        └─> optional note in intervals.icu
```

- **Sources** are read-only. intervals.icu and WHOOP through their official APIs,
  TrainingPeaks through the Premium calendar feed (it has no personal API). No
  private API is used or reverse engineered.
- **Storage** is one DuckDB file. Every raw response is kept (append only);
  parsed records are upserted, so re-running a sync never creates duplicates.
- **The model** compares the last 7 days with the 60 days before them:
  - HRV as ln(RMSSD), scored as a z-score against the baseline
  - resting heart rate in bpm above the baseline
  - sleep last night and over 3 nights against WHOOP's baseline sleep need
  Thresholds live in `config/rules.yaml`. Each stored status records the rule
  version that produced it.
- **Training load** comes from intervals.icu for anyone with an intervals.icu id:
  fitness (CTL, 42-day load), fatigue (ATL, 7-day load), form (fitness minus
  fatigue, with intervals.icu's zones on form as % of fitness: transition, fresh,
  grey zone, optimal, high risk), hours and load of the last 7 days against the 4
  weeks before, and what is planned for the next 7 days. It is context: it does
  not change the status.
- **Athlete monitoring** (intervals.icu): wellness comments and comments on
  activities (the athlete's and yours), feel (strong to weak) and RPE per session,
  sick and injured periods from the calendar, and energy balance: calories and
  carbs the athlete logs in the wellness entry against calories burned in
  training, with carbs in g/kg from their latest weight. A day without an entry
  stays empty, never zero. Like training load, this is context for the status.
- **Season and races** (intervals.icu): A, B and C races a year back and ahead.
  For each race: fitness and form on race morning (the day before), from
  intervals.icu's own projection of the planned workouts, or measured for past
  races. Form is checked against a target per priority in `config/rules.yaml`
  (A: +5 to +20% of fitness, B: -10 to +20%, C: -30 to +20%): on track, too
  tired or too fresh. A race more than 3 days past the last planned workout reads
  "not planned yet", since the projection then only shows rest. Context only.
- **Power profile** (intervals.icu, rides): best power from 5 s to 60 min for
  the last 6 weeks, the 6 weeks before and the last 12 months, in W and W/kg,
  with critical power and W′ from intervals.icu's 2-parameter model. CP is kept
  per day, so a CP trend builds up. Rides without a power meter, and rides
  synced from Strava (which intervals.icu cannot share through its API), have
  no power. Context only; it never changes the status.
- **Coach rating**: once a week you rate each athlete green (on track), amber
  (watch) or red (concern) with a short note. It sits next to the automatic daily
  status, never changes it, and is kept per week as history. It is stored only
  in the local database.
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
| 5 | Nutrition | skipped for version 1 (Hexis has no API) |
| 6 | Morning job, intervals.icu note, local daily schedule | done, verified live; 7-day unattended run pending |
| 7 | Athletes through intervals.icu, training load, team dashboard | done, verified on real data |
| 8 | Athlete comments, sick and injured log, energy balance | done, verified on real data |
| 9 | Weekly coach rating (red, amber, green) | done |
| 10 | Power profile (CP, W′, power-duration) | done, verified on real data |
| 11 | Season calendar with race readiness | done, verified on real data |
| 12 | Weekly coach report | done, verified on real data |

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

### intervals.icu and your athletes

In intervals.icu: Settings, Developer Settings. Copy the API key into `.env` as
`READINESS_INTERVALS_API_KEY` and your own athlete id (`i123456`) as
`READINESS_ATHLETE_ME__INTERVALS_ATHLETE_ID` (or `intervals_athlete_id: i123456`
in `athletes.yaml`). Then:

```bash
uv run readiness athletes          # who your key can see, and who is configured
uv run readiness athletes --add    # add the missing ones to config/athletes.yaml
```

Only add athletes who agreed to this. Added athletes use intervals.icu for
recovery and plan and get no note; edit `config/athletes.yaml` to change a name,
`sleep_need_hours` or anything else. The next morning job loads 120 days of their
history, so their status works from the first day (21 days are needed).

### Optional: a daily note in intervals.icu

Set `notifier: intervals_note` for an athlete to also get the status as a note
in their intervals.icu calendar.

The note sits on the day itself: the status in the title (`🟢 Readiness: Go`),
the flagged reasons in the body (all reasons when nothing is flagged). There is
one note per athlete and day. Running again updates it; it is never duplicated.
The tool only ever edits notes that carry its own `external_id`
(`readiness:<athlete>:<date>`), never your coach's notes or any workout.

## Daily use

One command does the whole morning:

```bash
uv run readiness morning
```

For every athlete it syncs their sources (WHOOP, TrainingPeaks, intervals.icu
wellness, workouts and activities), then waits for today's recovery to arrive
(checking every 10 minutes for up to 2 hours; `READINESS_MORNING_POLL_MINUTES`,
`READINESS_MORNING_WAIT_MINUTES`). Then it stores the status and publishes the
note. If recovery is still not scored, the note says `insufficient data`; a later
run that day replaces it. `--no-wait` skips the waiting.

### Run it every morning on your laptop

```bash
uv run readiness schedule --time 07:00            # show what would be installed
uv run readiness schedule --time 07:00 --install
uv run readiness schedule --remove
```

- **macOS:** a launchd agent in `~/Library/LaunchAgents`. If the Mac is asleep at
  that time, the job runs when it wakes.
- **Linux:** a systemd user timer with catch-up after sleep (`Persistent=true`).
  Run `loginctl enable-linger $USER` if it should run while you are logged out.
- **Windows** is not supported; run `readiness morning` from Task Scheduler by hand.

Nothing runs while the laptop is off, so no note appears that day. Run the command
by hand later, or choose a time when the laptop is usually on.

Logs go to `data/logs/morning.log` (rotated). When a run fails, the job shows a
desktop notification and writes `data/logs/last_failure.txt`. The next successful
run deletes the file. Only one morning job runs at a time.

### The dashboard

```bash
uv run readiness dashboard
```

Open http://127.0.0.1:8501. It starts on the team page: one row per athlete with
status, your weekly rating, the reasons, today's plan, critical power, next race, fitness, fatigue, form, hours and load, and a
strip with each athlete's status over the last 28 days, and everyone's races over
the next 12 months. Pick an athlete at the
top for their page: status and reasons, today's plan, your rating for this
week (with 8 weeks of ratings next to the daily statuses), training load (with a
fitness and fatigue chart), season and races (with the projection to race day),
power profile, 8 weeks of HRV, resting HR and sleep, and the next 7
days. `--athlete me` opens on one athlete; `--date 2026-11-28` shows another day;
`--fixtures` shows synthetic data.

The dashboard reads; the morning job fetches the data. Its only write is your
weekly rating, to the local database; if the morning job is running at that
moment, it asks you to try again in a minute. It listens on this
computer only, never on a public port. To reach it from another device, use
Tailscale or an SSH tunnel. `readiness status --athlete <id>` prints one
athlete's status in the terminal.

### The weekly report

```bash
uv run readiness report                    # the last full week (Monday to Sunday)
uv run readiness report --week 2026-11-23  # any day of another week
```

One HTML file per week in `data/reports/`, to print or forward: a team overview,
then a page per athlete with the daily statuses, your rating and note, a "worth
a look" list (talk-to-coach days, sick or injured, load far from the 4-week
average, form in high risk, rough sessions, a race that is not on track, a CP
drop), hours, load, fitness change, comments, nutrition logging, CP and what is
ahead. The morning job writes it on its first run of each week, and the team
page has a download button for the last full week. It is not sent anywhere.

### Lactate sheet

```bash
uv run readiness lactate             # new comments, Excel and the shared sheet, now
uv run readiness lactate --dry-run   # count the sheet rows, send nothing
uv run readiness lactate --force     # read every session's intervals again
```

Athletes who log lactate as comments on their activities in intervals.icu, such
as "Na blok 2: 1.7", get those values in `data/lactate.xlsx`. The morning job
rebuilds it from the local database every day, so it never holds duplicates
(edits in the file are overwritten). It reads other separators ("Na blok 4;
4.8"), the block's power ("Na blok 1 260 watt: 4.2"), a repeat ("2de meting
2.6") and "lactaat 2.1" or "La: 2.1" without a block. Sheets: every reading with
the original comment and a link to the activity; one row per session with a
column per block; and how it is read. A value outside 0.3–25 mmol/L, one the
athlete doubts ("twijfel") or a comment that cannot be read gets a note in the
Check column instead of a guess. Only the athlete's own comments count. The
first sync reads comments for the last 120 days, then the last 14 days daily.

**Power, HR and core temperature per block** come from intervals.icu. Its list
of efforts also holds the warm-up and short bursts, so block N is the Nth effort
of the length in the session name ("LT1 - 6 x 20m", "2 x (3 x 20m)", within
15%). One extra effort of that length is left out only when it is the first or
last and clearly easier (a warm-up or cool-down). When the count still does not
add up, or the name has no "N x M min", nothing is guessed: the Check column says
"block not found in intervals.icu" and the power the athlete wrote, if any, is
used ("power as written"). Fix the intervals in intervals.icu and the next run
picks them up. Core temperature (avg over the block, and over its last minute)
needs a CORE sensor on the activity.

**Shared Google Sheet (optional).** The same rows, newest first, go to one tab
of a Google Sheet, through a Google Cloud service account (a robot account):

1. In [Google Cloud console](https://console.cloud.google.com/): create a
   project, enable the **Google Sheets API**, and create a **service account**
   (no roles needed). Under its Keys, add a JSON key; save it as
   `data/google-service-account.json` (never commit it; `data/` is ignored).
2. Share the spreadsheet with the service account's email
   (`…@….iam.gserviceaccount.com`) as **Editor**.
3. In `.env`: `READINESS_LACTATE_SHEET_ID` (the part of the sheet's URL between
   `/d/` and `/edit`) and `READINESS_LACTATE_SHEET_TAB` (default
   `Automated_lactate`). The tab must exist.
4. `uv run readiness lactate --dry-run`, then `uv run readiness lactate`.

The tool rewrites that tab only (after each morning run, and on **Refresh
sheets** on the team page). It never creates, renames or deletes tabs,
never touches the other tabs, and refuses a tab that holds anything but its own
table. Typing in the tab is overwritten: correct the comment or the intervals in
intervals.icu instead. Cells are written as plain values, so a comment starting
with `=` never becomes a formula.

### Gear

```bash
uv run readiness gear             # read the Gear tab and rides, fill Automated_gear
uv run readiness gear --dry-run   # count the rows, send nothing
```

The team keeps a **register** in a `Gear` tab of the shared sheet: one row per
bike, part or piece of kit. The tool only reads it. Columns (any order; Dutch
names such as Naam, Renner, Fiets, Sinds also work):

| Column | Needed | Meaning |
|---|---|---|
| Item | yes | a name, e.g. `Aeroad`, `Chain #3`, `Zipp 404`, `Lactate Pro #1` |
| Type | yes | `bike`, `wheels`, `tyres`, `chain`, `cassette`, or anything else (`power meter`, `CORE sensor`, `lactate meter`) |
| Athlete | yes | the athlete's name as in `athletes.yaml`, or `team` |
| Bike | for parts | the Item name of the bike it is fitted to |
| Ride name | for bikes | the bike's name on rides (Garmin or Strava), or its id (`b123…`) if it has no name; default: Item |
| Short name | when several | the word an athlete writes in a comment to pick these wheels or tyres, e.g. `60mm` |
| Since / Until | | fitted on / removed on (empty: still fitted) |
| Last service | | counting for the service interval restarts here |
| Start km | | km already on it when fitted |
| Service km / Service days | | the service or replacement interval |
| Serial, Notes | | anything |

A ride counts for a bike when the ride's bike matches its Ride name, and for every
part fitted to that bike on that day. **If a bike has one set of wheels (or
tyres), every ride counts for it.** With several, the athlete's comment on the
ride picks one by its short name ("met de 60mm"); without it the ride counts for
none of them and the Check column says how many. Indoor rides (trainer, Zwift)
do not count for wheels and tyres. Replace a part by filling in Until on the old
row and adding a new row.

The tool writes `Automated_gear` (the tab must exist): per item the status
(🔴 overdue, 🟠 due soon from 90%, 🟢 ok), km and days since service, km total,
hours, rides and last ride. Bikes seen on rides in the last year that are not in
the register are listed at the end, with what to put in Ride name. The dashboard
shows gear on the athlete page, a Gear column in the team table and the team's own
equipment. Bike, wheels and tyres also appear in the lactate rows. Rides are read
back to the oldest Since date (at most 3 years), then the last two weeks daily.
**Refresh sheets** on the team page does gear and lactate in one go.

## Configuration

| File | Holds | Committed |
|---|---|---|
| `.env` | client ID and secret, API key, feed URLs, paths | no |
| `config/athletes.yaml` | athletes, timezone, which sources each one has | no |
| `config/rules.yaml` | status thresholds, `rule_version`, race-day form targets | yes |
| `data/` | database, weekly reports, lactate.xlsx, OAuth tokens (mode 0600), Google key | no |

Secrets per athlete use `READINESS_ATHLETE_<ID>__<NAME>`, for example
`READINESS_ATHLETE_ME__TP_ICS_URL`.

Changing a threshold in `rules.yaml`: bump `rule_version` too. Useful settings:

- `history.min_days` (21): fewer scored days gives `insufficient data`. For an
  intervals.icu athlete a day counts once both HRV and resting HR have arrived.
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
  sources/   whoop.py, trainingpeaks.py, intervals.py, registry.py, base.py
  storage/   db.py, schema.sql
  model/     baselines.py, rules.py, load.py (fitness, fatigue, hours)
  app/       dashboard.py, data.py, fixtures.py
  notify/    base.py, intervals_note.py, local.py (failure alerts)
  jobs/      morning.py (the daily job), schedule.py (launchd / systemd)
  cli.py     the `readiness` command
config/      rules.yaml, athletes.example.yaml
tests/       tests and synthetic fixtures
```

## Open questions

- Should the job later move to an always-on machine, so it runs while the laptop
  is closed? The code does not depend on where it runs.
