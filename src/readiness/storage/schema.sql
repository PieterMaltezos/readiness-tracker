-- Every table carries athlete_id and every key includes it.
-- Times are stored as TIMESTAMPTZ (UTC); durations in minutes.

CREATE TABLE IF NOT EXISTS raw_payloads (
    athlete_id  VARCHAR     NOT NULL,
    source      VARCHAR     NOT NULL,
    endpoint    VARCHAR     NOT NULL,
    fetched_at  TIMESTAMPTZ NOT NULL,
    payload     JSON        NOT NULL
);  -- append only

CREATE TABLE IF NOT EXISTS sync_state (
    athlete_id      VARCHAR     NOT NULL,
    source          VARCHAR     NOT NULL,
    resource        VARCHAR     NOT NULL,
    last_success_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, source, resource)
);

CREATE TABLE IF NOT EXISTS whoop_cycle (
    athlete_id         VARCHAR NOT NULL,
    cycle_id           BIGINT  NOT NULL,
    start_at           TIMESTAMPTZ NOT NULL,
    end_at             TIMESTAMPTZ,          -- NULL while the cycle is ongoing
    timezone_offset    VARCHAR,
    score_state        VARCHAR NOT NULL,
    strain             DOUBLE,
    kilojoule          DOUBLE,
    average_heart_rate INTEGER,
    max_heart_rate     INTEGER,
    created_at         TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, cycle_id)
);

CREATE TABLE IF NOT EXISTS whoop_sleep (
    athlete_id        VARCHAR NOT NULL,
    sleep_id          VARCHAR NOT NULL,      -- UUID in v2
    cycle_id          BIGINT  NOT NULL,
    start_at          TIMESTAMPTZ NOT NULL,
    end_at            TIMESTAMPTZ NOT NULL,
    timezone_offset   VARCHAR,
    wake_date         DATE    NOT NULL,      -- local date of end_at in the athlete's timezone
    nap               BOOLEAN NOT NULL,
    score_state       VARCHAR NOT NULL,
    in_bed_min        DOUBLE,
    awake_min         DOUBLE,
    no_data_min       DOUBLE,
    light_min         DOUBLE,
    sws_min           DOUBLE,
    rem_min           DOUBLE,
    asleep_min        DOUBLE,                -- light + slow wave + REM
    need_min          DOUBLE,                -- sum of WHOOP sleep_needed components
    need_baseline_min DOUBLE,                -- WHOOP baseline need, without debt or strain
    sleep_cycle_count INTEGER,
    disturbance_count INTEGER,
    respiratory_rate  DOUBLE,
    performance_pct   DOUBLE,
    consistency_pct   DOUBLE,
    efficiency_pct    DOUBLE,
    created_at        TIMESTAMPTZ NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, sleep_id)
);

CREATE TABLE IF NOT EXISTS whoop_recovery (
    athlete_id         VARCHAR NOT NULL,
    cycle_id           BIGINT  NOT NULL,
    sleep_id           VARCHAR NOT NULL,
    score_state        VARCHAR NOT NULL,
    user_calibrating   BOOLEAN,
    recovery_score     DOUBLE,
    resting_heart_rate DOUBLE,
    hrv_rmssd_ms       DOUBLE,
    spo2_pct           DOUBLE,
    skin_temp_c        DOUBLE,
    created_at         TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, cycle_id)
);

CREATE TABLE IF NOT EXISTS whoop_workout (
    athlete_id       VARCHAR NOT NULL,
    workout_id       VARCHAR NOT NULL,       -- UUID in v2
    start_at         TIMESTAMPTZ NOT NULL,
    end_at           TIMESTAMPTZ NOT NULL,
    timezone_offset  VARCHAR,
    local_date       DATE    NOT NULL,
    sport_name       VARCHAR,
    sport_id         INTEGER,
    score_state      VARCHAR NOT NULL,
    strain           DOUBLE,
    average_heart_rate INTEGER,
    max_heart_rate   INTEGER,
    kilojoule        DOUBLE,
    percent_recorded DOUBLE,
    distance_m       DOUBLE,
    altitude_gain_m  DOUBLE,
    zone0_min DOUBLE, zone1_min DOUBLE, zone2_min DOUBLE,
    zone3_min DOUBLE, zone4_min DOUBLE, zone5_min DOUBLE,
    created_at       TIMESTAMPTZ NOT NULL,
    updated_at       TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, workout_id)
);

-- TrainingPeaks (and later intervals.icu) planned sessions, keyed on the feed UID.
CREATE TABLE IF NOT EXISTS planned_session (
    athlete_id    VARCHAR NOT NULL,
    uid           VARCHAR NOT NULL,
    date          DATE    NOT NULL,          -- local calendar date
    title         VARCHAR NOT NULL,
    description   VARCHAR,
    duration_min  DOUBLE,
    planned_tss   DOUBLE,                    -- often missing in the feed
    intensity_est VARCHAR NOT NULL,          -- easy | moderate | hard | unknown
    sport         VARCHAR,                   -- from "Workout type:" or the title prefix
    completed     BOOLEAN NOT NULL DEFAULT FALSE,
    actual_duration_min DOUBLE,              -- actuals are kept out of description
    tags          VARCHAR[],                 -- extra load besides intensity, e.g. heat
    first_seen_at TIMESTAMPTZ NOT NULL,
    last_seen_at  TIMESTAMPTZ NOT NULL,
    removed_at    TIMESTAMPTZ,               -- set when gone from the feed window
    PRIMARY KEY (athlete_id, uid)
);

-- Columns added after the first release: keep existing databases in step.
ALTER TABLE planned_session ADD COLUMN IF NOT EXISTS tags VARCHAR[];
ALTER TABLE planned_session ADD COLUMN IF NOT EXISTS source VARCHAR;  -- NULL: trainingpeaks

-- Append-style log of every add, move, change, removal and restore.
CREATE TABLE IF NOT EXISTS planned_session_history (
    athlete_id    VARCHAR NOT NULL,
    uid           VARCHAR NOT NULL,
    seen_at       TIMESTAMPTZ NOT NULL,
    change        VARCHAR NOT NULL,          -- added | moved | changed | removed | restored
    date          DATE    NOT NULL,
    previous_date DATE,
    title         VARCHAR,
    duration_min  DOUBLE,
    intensity_est VARCHAR,
    PRIMARY KEY (athlete_id, uid, seen_at)
);

-- One status per athlete and day; recomputing a day replaces it.
CREATE TABLE IF NOT EXISTS daily_readiness (
    athlete_id   VARCHAR NOT NULL,
    date         DATE    NOT NULL,
    status       VARCHAR NOT NULL,           -- go | caution | talk to coach | insufficient data
    reasons      VARCHAR[] NOT NULL,         -- "level: text", flags first
    metrics      JSON,
    rule_version VARCHAR NOT NULL,
    computed_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, date)
);

ALTER TABLE whoop_sleep ADD COLUMN IF NOT EXISTS need_baseline_min DOUBLE;

-- The intervals.icu note this tool created for each athlete and day.
CREATE TABLE IF NOT EXISTS intervals_note (
    athlete_id   VARCHAR NOT NULL,
    date         DATE    NOT NULL,
    event_id     BIGINT  NOT NULL,
    status       VARCHAR NOT NULL,
    published_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, date)
);

-- intervals.icu wellness, one row per athlete and local date. The athlete's own
-- wearable (WHOOP, Garmin, Oura, ...) syncs these values into intervals.icu.
CREATE TABLE IF NOT EXISTS intervals_wellness (
    athlete_id     VARCHAR NOT NULL,
    date           DATE    NOT NULL,
    hrv_rmssd_ms   DOUBLE,
    resting_hr_bpm DOUBLE,
    sleep_min      DOUBLE,
    sleep_score    DOUBLE,
    readiness      DOUBLE,
    ctl            DOUBLE,                   -- fitness (42-day load average)
    atl            DOUBLE,                   -- fatigue (7-day load average)
    ramp_rate      DOUBLE,
    updated_at     TIMESTAMPTZ,
    PRIMARY KEY (athlete_id, date)
);

-- Completed activities from intervals.icu: only what load and hours need.
CREATE TABLE IF NOT EXISTS intervals_activity (
    athlete_id      VARCHAR NOT NULL,
    activity_id     VARCHAR NOT NULL,
    date            DATE    NOT NULL,        -- local start date
    sport           VARCHAR,
    moving_min      DOUBLE,
    training_load   DOUBLE,
    paired_event_id BIGINT,                  -- the planned workout it completed
    PRIMARY KEY (athlete_id, activity_id)
);

-- Columns added in phase 8 (nutrition, subjective data). NULL means not entered.
ALTER TABLE intervals_wellness ADD COLUMN IF NOT EXISTS kcal_consumed DOUBLE;
ALTER TABLE intervals_wellness ADD COLUMN IF NOT EXISTS carbs_g DOUBLE;
ALTER TABLE intervals_wellness ADD COLUMN IF NOT EXISTS protein_g DOUBLE;
ALTER TABLE intervals_wellness ADD COLUMN IF NOT EXISTS fat_g DOUBLE;
ALTER TABLE intervals_wellness ADD COLUMN IF NOT EXISTS weight_kg DOUBLE;
ALTER TABLE intervals_wellness ADD COLUMN IF NOT EXISTS comments VARCHAR;
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS name VARCHAR;
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS work_kj DOUBLE;
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS kcal DOUBLE;
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS carbs_used_g DOUBLE;
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS carbs_ingested_g DOUBLE;
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS feel INTEGER;   -- 1 strong .. 5 weak
ALTER TABLE intervals_activity ADD COLUMN IF NOT EXISTS rpe INTEGER;    -- 1 .. 10

-- Comments on activities (athlete and coach), from intervals.icu.
CREATE TABLE IF NOT EXISTS intervals_message (
    athlete_id   VARCHAR NOT NULL,
    message_id   BIGINT  NOT NULL,
    activity_id  VARCHAR NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    author       VARCHAR,
    by_athlete   BOOLEAN NOT NULL,
    content      VARCHAR NOT NULL,
    PRIMARY KEY (athlete_id, message_id)
);

-- Sick and injured periods from the intervals.icu calendar.
CREATE TABLE IF NOT EXISTS intervals_health (
    athlete_id  VARCHAR NOT NULL,
    event_id    BIGINT  NOT NULL,
    category    VARCHAR NOT NULL,           -- SICK | INJURED
    start_date  DATE    NOT NULL,
    end_date    DATE,                       -- inclusive; NULL means open
    name        VARCHAR,
    description VARCHAR,
    PRIMARY KEY (athlete_id, event_id)
);

-- Best power per duration (rides) from intervals.icu, for three periods ending on
-- as_of: recent (42 days), previous (the 42 days before) and season (365 days).
-- Only the latest fetch is kept; the CP models below keep their history.
CREATE TABLE IF NOT EXISTS intervals_power_curve (
    athlete_id  VARCHAR NOT NULL,
    period      VARCHAR NOT NULL,           -- recent | previous | season
    secs        INTEGER NOT NULL,
    as_of       DATE    NOT NULL,
    start_date  DATE    NOT NULL,
    end_date    DATE    NOT NULL,
    watts       DOUBLE  NOT NULL,
    wkg         DOUBLE,
    activity_id VARCHAR,
    PRIMARY KEY (athlete_id, period, secs)
);

-- intervals.icu's power models fitted to each period's curve, one row per day.
CREATE TABLE IF NOT EXISTS intervals_power_model (
    athlete_id VARCHAR NOT NULL,
    as_of      DATE    NOT NULL,
    period     VARCHAR NOT NULL,
    model      VARCHAR NOT NULL,            -- MS_2P | MORTON_3P | FFT_CURVES | ECP
    cp         INTEGER,                     -- critical power, W
    w_prime    INTEGER,                     -- J
    p_max      INTEGER,                     -- W
    ftp        INTEGER,
    weight_kg  DOUBLE,
    PRIMARY KEY (athlete_id, as_of, period, model)
);

-- A, B and C races from the intervals.icu calendar, a year back and a year ahead.
CREATE TABLE IF NOT EXISTS intervals_race (
    athlete_id  VARCHAR NOT NULL,
    event_id    BIGINT  NOT NULL,
    priority    VARCHAR NOT NULL,           -- A | B | C
    date        DATE    NOT NULL,
    name        VARCHAR,
    sport       VARCHAR,
    description VARCHAR,
    PRIMARY KEY (athlete_id, event_id)
);

-- intervals.icu's projection of fitness and fatigue from today to the last race,
-- from the planned workouts; planned_load is the day's planned workouts. Replaced
-- on every sync. Past the last planned workout it assumes no training.
CREATE TABLE IF NOT EXISTS intervals_projection (
    athlete_id   VARCHAR NOT NULL,
    date         DATE    NOT NULL,
    fetched_on   DATE    NOT NULL,
    ctl          DOUBLE,
    atl          DOUBLE,
    planned_load DOUBLE  NOT NULL,
    PRIMARY KEY (athlete_id, date)
);

-- The coach's own weekly rating per athlete (the dashboard's only write). Local only.
CREATE TABLE IF NOT EXISTS coach_rating (
    athlete_id VARCHAR     NOT NULL,
    week_start DATE        NOT NULL,        -- Monday
    rating     VARCHAR     NOT NULL CHECK (rating IN ('green', 'amber', 'red')),
    note       VARCHAR,
    set_at     TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, week_start)
);

-- One row per athlete and wake-up date: the main (non-nap) sleep ending on that
-- local date, joined to its recovery. If two main sleeps end on one date, the
-- later one wins.
CREATE OR REPLACE VIEW whoop_daily AS
SELECT
    s.athlete_id,
    s.wake_date,
    s.sleep_id,
    s.score_state      AS sleep_state,
    s.asleep_min,
    s.need_min,
    s.need_baseline_min,
    r.score_state      AS recovery_state,
    r.recovery_score,
    r.resting_heart_rate,
    r.hrv_rmssd_ms
FROM (
    SELECT *, row_number() OVER (
        PARTITION BY athlete_id, wake_date ORDER BY end_at DESC
    ) AS rn
    FROM whoop_sleep
    WHERE NOT nap
) s
LEFT JOIN whoop_recovery r
    ON r.athlete_id = s.athlete_id AND r.sleep_id = s.sleep_id
WHERE s.rn = 1;

-- Lactate: power, heart rate and core temperature per block, from intervals.icu.
-- One row per activity that has lactate comments; matched is false when the blocks
-- could not be found with confidence (then no block rows are stored).
CREATE TABLE IF NOT EXISTS lactate_activity (
    athlete_id   VARCHAR NOT NULL,
    activity_id  VARCHAR NOT NULL,
    fetched_at   TIMESTAMPTZ NOT NULL,
    planned      VARCHAR,                  -- e.g. "6 x 20 min", read from the session name
    found        INTEGER,                  -- efforts of that length in the activity
    matched      BOOLEAN NOT NULL,
    PRIMARY KEY (athlete_id, activity_id)
);

CREATE TABLE IF NOT EXISTS lactate_block (
    athlete_id   VARCHAR NOT NULL,
    activity_id  VARCHAR NOT NULL,
    block        INTEGER NOT NULL,         -- 1 = the first effort of the planned length
    minutes      DOUBLE,
    power_w      DOUBLE,
    hr_bpm       DOUBLE,
    core_avg_c   DOUBLE,                   -- core temperature over the block
    core_end_c   DOUBLE,                   -- over its last minute
    PRIMARY KEY (athlete_id, activity_id, block)
);

-- Gear, from each athlete's intervals.icu gear list (bikes, components, reminders).
-- Rewritten per athlete on each sync. Rides carry the bike they were on.
DROP TABLE IF EXISTS gear_item;  -- the earlier sheet-based register

CREATE TABLE IF NOT EXISTS intervals_gear (
    athlete_id     VARCHAR NOT NULL,
    gear_id        VARCHAR NOT NULL,
    type           VARCHAR,
    name           VARCHAR,
    component      BOOLEAN,
    component_ids  VARCHAR[],                -- for a bike: its attached components
    km             DOUBLE,
    hours          DOUBLE,
    rides          INTEGER,
    purchased      DATE,
    retired        DATE,
    PRIMARY KEY (athlete_id, gear_id)
);

CREATE TABLE IF NOT EXISTS intervals_gear_reminder (
    athlete_id     VARCHAR NOT NULL,
    gear_id        VARCHAR NOT NULL,
    reminder_id    BIGINT  NOT NULL,
    name           VARCHAR,
    km             DOUBLE,                   -- limits; NULL or 0 = not used
    hours          DOUBLE,
    rides          INTEGER,
    days           INTEGER,
    km_used        DOUBLE,
    hours_used     DOUBLE,
    rides_used     INTEGER,
    days_used      INTEGER,
    snoozed_until  DATE,
    PRIMARY KEY (athlete_id, gear_id, reminder_id)
);

CREATE TABLE IF NOT EXISTS intervals_bike (       -- the athlete's bikes, id -> name
    athlete_id  VARCHAR NOT NULL,
    gear_id     VARCHAR NOT NULL,
    name        VARCHAR,
    PRIMARY KEY (athlete_id, gear_id)
);

CREATE TABLE IF NOT EXISTS gear_ride (
    athlete_id   VARCHAR NOT NULL,
    activity_id  VARCHAR NOT NULL,
    date         DATE    NOT NULL,
    sport        VARCHAR,
    indoor       BOOLEAN NOT NULL,
    gear_id      VARCHAR,
    distance_km  DOUBLE,
    moving_h     DOUBLE,
    PRIMARY KEY (athlete_id, activity_id)
);

CREATE TABLE IF NOT EXISTS gear_sync (           -- how far back rides were read
    athlete_id  VARCHAR NOT NULL PRIMARY KEY,
    oldest      DATE    NOT NULL,
    synced_at   TIMESTAMPTZ NOT NULL
);

-- Fatigued power (phase 13): per ride, the best power per duration from efforts
-- that start once the ride's work reaches each threshold in rules.yaml, worked out
-- from the ride's power stream. thresholds holds the thresholds used ("1000,2000"),
-- so a change in rules.yaml works the rides out again. A ride without power keeps
-- its fatigue_ride row (no best rows), so its stream is not read again.
CREATE TABLE IF NOT EXISTS fatigue_ride (
    athlete_id  VARCHAR     NOT NULL,
    activity_id VARCHAR     NOT NULL,
    date        DATE        NOT NULL,
    work_kj     DOUBLE,
    thresholds  VARCHAR     NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, activity_id)
);

CREATE TABLE IF NOT EXISTS fatigue_best (
    athlete_id  VARCHAR NOT NULL,
    activity_id VARCHAR NOT NULL,
    after_kj    INTEGER NOT NULL,
    secs        INTEGER NOT NULL,
    watts       DOUBLE  NOT NULL,
    PRIMARY KEY (athlete_id, activity_id, after_kj, secs)
);

-- Weather (phase 14) from Open-Meteo. Places are rounded to 0.1 degree (about
-- 10 km) before they are sent; place_key is "lat,lon" at that rounding.
-- Place names from athletes.yaml, looked up once (Open-Meteo geocoding).
CREATE TABLE IF NOT EXISTS weather_place (
    query    VARCHAR     PRIMARY KEY,       -- as written in athletes.yaml
    name     VARCHAR,                       -- NULL: not found
    country  VARCHAR,
    lat      DOUBLE,
    lon      DOUBLE,
    found_at TIMESTAMPTZ NOT NULL
);

-- Which place an athlete's home and each race is, as of the last weather sync.
CREATE TABLE IF NOT EXISTS weather_link (
    athlete_id VARCHAR NOT NULL,
    kind       VARCHAR NOT NULL,            -- home | race
    ref        VARCHAR NOT NULL,            -- '' for home, the race's event id
    place_key  VARCHAR NOT NULL,
    label      VARCHAR,
    PRIMARY KEY (athlete_id, kind, ref)
);

-- Hourly weather and air quality per place: recent days and the forecast. A
-- later fetch replaces the hours it covers.
CREATE TABLE IF NOT EXISTS weather_hour (
    place_key   VARCHAR     NOT NULL,
    time        TIMESTAMPTZ NOT NULL,       -- start of the hour, UTC
    temp_c      DOUBLE,
    feels_c     DOUBLE,
    humidity    DOUBLE,
    precip_mm   DOUBLE,                     -- the preceding hour
    precip_pct  DOUBLE,
    code        INTEGER,                    -- WMO weather code
    wind_kmh    DOUBLE,
    gust_kmh    DOUBLE,
    wind_dir    DOUBLE,
    aqi         DOUBLE,                     -- European AQI
    pm2_5       DOUBLE,
    fetched_at  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (place_key, time)
);

-- Equipment (phase 15), entered by the coach on the dashboard. Local only.
-- A set-up per athlete and condition, for the tyre pressure advice.
CREATE TABLE IF NOT EXISTS equipment_setup (
    athlete_id    VARCHAR     NOT NULL,
    setup_id      INTEGER     NOT NULL,
    name          VARCHAR     NOT NULL,
    condition     VARCHAR     NOT NULL,     -- dry | wet | rough | any
    tyre_front_mm DOUBLE      NOT NULL,     -- measured width
    tyre_rear_mm  DOUBLE      NOT NULL,
    bike_kg       DOUBLE      NOT NULL,
    hookless      BOOLEAN     NOT NULL,
    rider_kg      DOUBLE,                   -- NULL: from intervals.icu
    notes         VARCHAR,
    updated_at    TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (athlete_id, setup_id)
);

-- Punctures, crashes and mechanicals.
CREATE TABLE IF NOT EXISTS equipment_incident (
    athlete_id    VARCHAR     NOT NULL,
    incident_id   INTEGER     NOT NULL PRIMARY KEY,
    date          DATE        NOT NULL,
    kind          VARCHAR     NOT NULL,     -- puncture | crash | mechanical | other
    where_on_bike VARCHAR,                  -- front | rear | both | –
    setup         VARCHAR,                  -- the set-up's name at the time
    notes         VARCHAR,
    created_at    TIMESTAMPTZ NOT NULL
);
-- The coach's own pressures for dry weather on decent tarmac (psi); NULL: estimate.
ALTER TABLE equipment_setup ADD COLUMN IF NOT EXISTS baseline_front_psi DOUBLE;
ALTER TABLE equipment_setup ADD COLUMN IF NOT EXISTS baseline_rear_psi DOUBLE;
