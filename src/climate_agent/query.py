"""DuckDB query layer over the climate project's published artefacts.

The climate pipeline emits flat tables, so a read-only SQL layer over them is
the whole query layer — no ingestion step. Everything is vendored into `data/`
so this repo has no dependency on a sibling checkout of the climate project:

- `rankings.csv`, `sensitivity.csv`, `sensitivity_summary.csv` — the published
  ranking, the 17-variant sweep, and Kendall's tau per variant.
- `agent/*.parquet` + `agent/manifest.json` — the pipeline's `export-agent`
  stage: the hourly cache re-aggregated into a UTCI histogram (by city, month,
  light and dew-point class), a month x hour-of-day profile, per-year totals
  and a few derived per-city columns. Small enough to vendor, rich enough that
  SQL can rebuild the ranking under a different comfort band, at night, or
  with a humidity filter. `air_monthly` is the odd one out: dust, PM10 and
  PM2.5 by month from the CAMS EAC4 reanalysis, a separate fetch over the same
  years, descriptive only — the ranking uses none of it.
- `methodology.md` — the pipeline's generated write-up, served by a tool.

All of `data/` must come from one pipeline run; `make data` copies it over.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import duckdb

log = logging.getLogger(__name__)

_DEFAULT_OUT = Path(__file__).resolve().parents[2] / "data"

# Only reads. DuckDB can write files (COPY ... TO, EXPORT DATABASE) and load
# extensions, so the model-supplied SQL is checked against an allowlist of
# opening keywords plus a denylist of the statements that reach the filesystem.
_ALLOWED_START = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)
_FORBIDDEN = re.compile(
    r"\b(attach|copy|create|delete|detach|drop|export|insert|install|load|"
    r"pragma|set|update|call)\b",
    re.IGNORECASE,
)

MAX_ROWS = 60

AGENT_TABLES = (
    "utci_histogram",
    "hourly_profile",
    "yearly",
    "monthly",
    "city_extras",
    "air_monthly",
)

# The relations whose numbers are recomputed rather than published.
_RECOMPUTED_RELATIONS = re.compile(
    r"\b(utci_histogram|hourly_profile|comfort_weight|baseline_weight)\b",
    re.IGNORECASE,
)

# The per-year relations: what a "has it changed" answer is built from.
_TREND_RELATIONS = re.compile(r"\b(yearly|monthly)\b", re.IGNORECASE)
_SUN_COLUMNS = re.compile(
    r"\b(\w*sunshine_\w+|(clear|sunny|overcast)_days\w*)\b", re.IGNORECASE
)
_YEAR_READ = re.compile(r"\byear\b|\bselect\s+(\w+\.)?\*", re.IGNORECASE)

# The raw precipitation columns (not the comfort penalty, `hours_rain_adj`).
_RAIN_COLUMNS = re.compile(
    r"\b(precip_mm\w*|wet_days\w*|(heavy_)?rain_(daylight_)?hours\w*)\b", re.IGNORECASE
)

_AIR_RELATIONS = re.compile(r"\bair_monthly\b", re.IGNORECASE)


def recomputes(sql: str) -> bool:
    """True when a statement rebuilds numbers from the aggregated hourly record."""
    return bool(_RECOMPUTED_RELATIONS.search(sql))


def reads_rain(sql: str) -> bool:
    """True when a statement reads the raw precipitation columns."""
    return bool(_RAIN_COLUMNS.search(sql))


def reads_sunshine(sql: str) -> bool:
    """True when a statement reads the sunshine columns."""
    return bool(_SUN_COLUMNS.search(sql))


def reads_years(sql: str) -> bool:
    """True when a statement reads individual years rather than the climatology.

    Averaging `monthly` over the years without naming `year` (a typical month's
    rain) is still the climatology.
    """
    return bool(_TREND_RELATIONS.search(sql)) and bool(_YEAR_READ.search(sql))


def reads_air(sql: str) -> bool:
    """True when a statement reads the monthly dust / PM10 / PM2.5 table."""
    return bool(_AIR_RELATIONS.search(sql))


class QueryError(Exception):
    """Raised for SQL this layer refuses to run, or that DuckDB rejects."""


def out_dir() -> Path:
    return Path(os.environ.get("CLIMATE_OUT_DIR", _DEFAULT_OUT))


@lru_cache(maxsize=1)
def manifest() -> dict:
    """The export manifest, or {} when the agent tables are not vendored."""
    path = out_dir() / "agent" / "manifest.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def _band(m: dict) -> dict[str, float]:
    return dict(
        m.get("comfort", {}).get("band")
        or {"cold_zero": 3.0, "cold_full": 9.0, "warm_full": 26.0, "warm_zero": 32.0}
    )


@lru_cache(maxsize=1)
def _connection() -> duckdb.DuckDBPyConnection:
    d = out_dir()
    rankings, sensitivity = d / "rankings.csv", d / "sensitivity.csv"
    if not rankings.exists():
        raise QueryError(
            f"{rankings} not found. Set CLIMATE_OUT_DIR to the directory holding "
            "rankings.csv (and the rest of the pipeline's out/), or run `make data`."
        )
    con = duckdb.connect(":memory:")
    agent = d / "agent"
    extras = agent / "city_extras.parquet"
    if extras.exists():
        # The derived per-city columns are folded into `rankings` so the model
        # finds night and humidity numbers where it already looks.
        con.execute(
            "CREATE TABLE rankings AS SELECT r.*, x.* EXCLUDE (city_id) "
            f"FROM read_csv_auto('{rankings}') r "
            f"LEFT JOIN read_parquet('{extras}') x USING (city_id)"
        )
    else:
        con.execute(
            f"CREATE TABLE rankings AS SELECT * FROM read_csv_auto('{rankings}')"
        )
    if sensitivity.exists():
        con.execute(
            f"CREATE TABLE sensitivity AS SELECT * FROM read_csv_auto('{sensitivity}')"
        )
    summary = d / "sensitivity_summary.csv"
    if summary.exists():
        con.execute(
            f"CREATE TABLE sensitivity_summary AS SELECT * FROM read_csv_auto('{summary}')"
        )

    # The CSVs are small and become in-memory tables: a view over a CSV
    # re-reads and re-infers the file on every query, and the model asks
    # several per turn. They stay CSV on disk because they are the pipeline's
    # published, diffable format.
    #
    # The parquet tables are views over their files. Parquet carries its schema
    # and column statistics, so a query reads only the columns and row groups it
    # needs, tens of milliseconds slower than from RAM. Loaded as tables, their
    # 80 MB on disk became about 500 MB of resident memory for the life of the
    # process, on a host that bills for memory by the minute.
    for name in (
        "utci_histogram",
        "hourly_profile",
        "yearly",
        "monthly",
        "air_monthly",
    ):
        path = agent / f"{name}.parquet"
        if path.exists():
            con.execute(f"CREATE VIEW {name} AS SELECT * FROM read_parquet('{path}')")

    m = manifest()
    profiles = m.get("comfort", {}).get("profiles") or {}
    if profiles:
        rows = ", ".join(
            f"('{name}', {b['cold_zero']}, {b['cold_full']}, {b['warm_full']}, {b['warm_zero']})"
            for name, b in profiles.items()
        )
        con.execute(
            "CREATE TABLE comfort_profiles(profile VARCHAR, cold_zero DOUBLE, cold_full DOUBLE, "
            f"warm_full DOUBLE, warm_zero DOUBLE); INSERT INTO comfort_profiles VALUES {rows}"
        )
    if m:
        con.execute("CREATE TABLE scoring_config(name VARCHAR, value VARCHAR)")
        con.executemany(
            "INSERT INTO scoring_config VALUES (?, ?)",
            [
                (k, json.dumps(v) if not isinstance(v, str) else v)
                for k, v in _flatten(m).items()
            ],
        )

    # The comfort weight as SQL, created here rather than by the model: the
    # read-only guard refuses CREATE in anything it is handed.
    con.execute(
        "CREATE MACRO comfort_weight(u, cold_zero, cold_full, warm_full, warm_zero) AS "
        "CASE WHEN u IS NULL THEN 0.0 ELSE greatest(0.0, least(1.0, "
        "least((u - cold_zero) / (cold_full - cold_zero), "
        "(warm_zero - u) / (warm_zero - warm_full)))) END"
    )
    b = _band(m)
    con.execute(
        "CREATE MACRO baseline_weight(u) AS comfort_weight(u, "
        f"{b['cold_zero']}, {b['cold_full']}, {b['warm_full']}, {b['warm_zero']})"
    )
    return con


def _flatten(d: dict, prefix: str = "") -> dict:
    out: dict = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten(v, key + "."))
        else:
            out[key] = v
    return out


@dataclass(frozen=True)
class QueryResult:
    """Rows as DuckDB returned them, before any rendering.

    `run_sql` renders this as text for the model's tool result; the agent-facing
    HTTP and MCP surface hands it out as JSON instead. Same query, same cap on
    rows, two shapes.
    """

    columns: list[str]
    rows: list[list[object]]
    truncated: bool


def run_query(sql: str) -> QueryResult:
    """Run a read-only SELECT and return at most `MAX_ROWS` rows.

    Everything asked for is logged at DEBUG, including the queries this refuses
    to run — watching the SQL is the cheapest way to see what a caller actually
    believes about the schema. `LOG_LEVEL=DEBUG` turns it on.
    """
    flat = " ".join(sql.split())
    if not _ALLOWED_START.match(sql) or _FORBIDDEN.search(sql):
        log.debug("sql REFUSED (not read-only): %s", flat)
        raise QueryError(
            "Only read-only SELECT and WITH statements are allowed; the words "
            "attach, copy, create, delete, detach, drop, export, insert, install, "
            "load, pragma, set, update and call are refused anywhere in the "
            "statement, comments included."
        )

    log.debug("sql: %s", flat)
    started = time.perf_counter()
    try:
        # A cursor is a second connection to the same in-memory database. The
        # model issues tool calls in parallel, and two executes on one
        # connection from two threads hand one of them the other's result set.
        with _connection().cursor() as cur:
            cur.execute(sql)
            columns = [c[0] for c in cur.description]
            rows = cur.fetchmany(MAX_ROWS + 1)
    except duckdb.Error as exc:
        log.debug(
            "sql FAILED after %.0fms: %s", (time.perf_counter() - started) * 1e3, exc
        )
        raise QueryError(str(exc)) from exc

    truncated = len(rows) > MAX_ROWS
    log.debug(
        "sql -> %d row%s%s in %.0fms",
        min(len(rows), MAX_ROWS),
        "" if len(rows) == 1 else "s",
        " (truncated)" if truncated else "",
        (time.perf_counter() - started) * 1e3,
    )
    return QueryResult(columns, [list(r) for r in rows[:MAX_ROWS]], truncated)


def run_sql(sql: str) -> str:
    """`run_query`, rendered as the markdown-ish table the model reads."""
    result = run_query(sql)
    if not result.rows:
        return "(no rows)"

    lines = [" | ".join(result.columns)]
    for row in result.rows:
        lines.append(" | ".join("" if v is None else _fmt(v) for v in row))
    if result.truncated:
        lines.append(f"... truncated at {MAX_ROWS} rows; add LIMIT or aggregate.")
    return "\n".join(lines)


def _fmt(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


# --- Facts about the data, for prompts and caveats ---------------------------


def _scalar(sql: str, default=None):
    try:
        row = _connection().execute(sql).fetchone()
    except (QueryError, duckdb.Error):
        return default
    return row[0] if row else default


@lru_cache(maxsize=1)
def counts() -> dict:
    """The numbers the prompt and the caveats quote, read rather than typed."""
    m = manifest()
    period = m.get("period", {})
    rain = m.get("penalties", {}).get("precipitation", {})
    sun = m.get("sunshine", {})
    air = m.get("air", {})
    air_days = air.get("day_thresholds", {})
    return {
        "n_cities": _scalar("SELECT count(*) FROM rankings", 1118),
        # Exports before min_population was written were all at the 500k floor.
        "min_population": int(m.get("min_population", 500000)),
        "n_ranked": _scalar(
            "SELECT count(*) FROM rankings WHERE rank IS NOT NULL", 1114
        ),
        "n_flagged": _scalar(
            "SELECT count(*) FROM rankings WHERE microclimate_risk", 578
        ),
        "n_variants": _scalar(
            "SELECT count(*) FROM sensitivity_summary WHERE variant <> 'baseline'", 16
        )
        + 1,
        "start_year": period.get("start_year", 2010),
        "end_year": period.get("end_year", 2024),
        "generated_on": m.get("generated_on"),
        "band": _band(m),
        "profile": m.get("comfort", {}).get("profile", "walking"),
        "has_agent_tables": bool(m),
        # Exports before the rain columns carry no wet_day_mm; 1 mm is the
        # convention the pipeline uses.
        "wet_day_mm": m.get("rain", {}).get("wet_day_mm", 1.0),
        "light_mm_h": rain.get("light_mm_h", 0.1),
        "heavy_mm_h": rain.get("heavy_mm_h", 1.0),
        "clear_day": sun.get("clear_day", 0.8),
        "sunny_day": sun.get("sunny_day", 0.5),
        "overcast_day": sun.get("overcast_day", 0.2),
        "has_air": bool(air),
        "air_start": air.get("start_year", period.get("start_year", 2010)),
        "air_end": air.get("end_year", period.get("end_year", 2024)),
        "air_grid_km": round(float(air.get("grid_deg", 0.75)) * 111 / 5) * 5,
        "dust_aod_day": air_days.get("dust_aod", 0.3),
        "pm10_spike_x": air_days.get("pm10_spike_x_median", 2.0),
    }


@lru_cache(maxsize=1)
def sensitivity_summary() -> dict[str, float]:
    """Kendall's tau against the baseline, keyed by variant. Empty if absent."""
    try:
        cur = _connection().execute(
            "SELECT variant, kendall_tau_vs_baseline FROM sensitivity_summary"
        )
    except (QueryError, duckdb.Error):
        return {}
    return {row[0]: float(row[1]) for row in cur.fetchall()}


def methodology(section: str = "") -> str:
    """The pipeline's generated write-up, whole or one `## section`."""
    path = out_dir() / "methodology.md"
    if not path.exists():
        return "No methodology document is vendored with this data."
    text = path.read_text()
    if not section.strip():
        return text
    wanted = section.strip().lower()
    parts = re.split(r"(?m)^(?=## )", text)
    for part in parts:
        heading = (
            part.splitlines()[0].lstrip("# ").strip().lower() if part.strip() else ""
        )
        if wanted in heading:
            return part.strip()
    headings = [
        p.splitlines()[0].lstrip("# ").strip() for p in parts if p.startswith("## ")
    ]
    return f"No section matching {section!r}. Sections: {', '.join(headings)}."


@lru_cache(maxsize=1)
def city_index() -> dict[str, dict]:
    """Every city keyed by name, for callers that need facts without writing SQL."""
    cur = _connection().execute(
        "SELECT name, country, rank, microclimate_risk, microclimate_reason, "
        "is_reference, comfort_hours_yr FROM rankings"
    )
    columns = [c[0] for c in cur.description]
    return {row[0]: dict(zip(columns, row)) for row in cur.fetchall()}


@lru_cache(maxsize=1)
def volatility_index() -> dict[str, dict]:
    """Rank volatility keyed by city name. Empty if sensitivity.csv is absent."""
    try:
        cur = _connection().execute(
            "SELECT name, rank_volatility, rank_median, metric_raw_hours, "
            "metric_worst_month FROM sensitivity"
        )
    except duckdb.Error:
        return {}
    columns = [c[0] for c in cur.description]
    return {row[0]: dict(zip(columns, row)) for row in cur.fetchall()}


# --- The schema the model reads ----------------------------------------------

# Hand-written meaning per column. The column *lists* come from DuckDB at
# runtime so a regenerated data/ cannot drift from this text; only the prose
# is maintained by hand.
NOTES: dict[str, dict[str, str]] = {
    "rankings": {
        "name": "UCDB's local spelling, accents kept, a few bilingual ('Gijón', 'Oviedo / Uviéu', 'Medellín'). Find a city with strip_accents(name) ILIKE '%oviedo%', not name = '...'",
        "rank": "1 = most comfortable. NULL only for cities below the population floor.",
        "rank_if_eligible": "rank the city would hold if the population floor were dropped",
        "microclimate_risk": "BOOLEAN. True when the ERA5 grid cell probably does not represent the city (coast or steep relief).",
        "microclimate_reason": "'coastal', 'relief', or 'coastal+relief'",
        "is_reference": "BOOLEAN. True for the yardstick cities the pipeline always includes. NOT the same as unranked: those above the floor carry a normal rank; only rank IS NULL means shown for comparison only.",
        "comfort_hours_yr": "THE HEADLINE METRIC: daylight hours per year in the comfort band (baseline band, half-sun exposure, rain-adjusted)",
        "comfort_fraction": "comfort_hours_yr / daylight_hours_yr",
        "worst_month_hours": "the lowest of the 12 month_XX_hours",
        "evenness_factor": "0-1, 1 = comfort spread evenly across the year. 1 - (stddev / mean) of the 12 monthly totals, clamped at 0",
        "longest_bad_streak_days": "longest run of consecutive days with under 1 comfortable hour, over the whole record",
        "utci_mean_daylight_c": "mean UTCI over daylight hours, degrees C",
        "comfort_hours_sun": "comfort hours assuming full sun exposure",
        "comfort_hours_shade": "comfort hours assuming full shade",
        "elev_offset_k": "lapse-rate correction applied, kelvin",
        "pm25_ugm3": "mean PM2.5 from CAMS, the one air-quality number the ranking uses. Requested as 2021-2023, but the archive starts in August 2022, so it is about 17 months. For seasons, dust or PM10 use air_monthly",
        "aq_factor": "the air-quality multiplier derived from pm25_ugm3 (1 = no penalty, floor 0.25)",
        "month_01_hours": "comfort hours in January; month_02_hours .. month_12_hours likewise",
        "composite": "comfort_hours_yr * evenness_factor * aq_factor. Drives `rank`.",
        "comfort_hours_night_yr": "comfortable hours per year after dark (solar elevation <= -6 deg), baseline band",
        "comfort_hours_24h_yr": "comfortable hours per year over all 24 hours, i.e. comfort_hours_yr + comfort_hours_night_yr",
        "night_hours_yr": "hours per year that count as night",
        "dewpoint_mean_daylight_c": "mean dew point over daylight hours, degrees C. Under 10 is dry, 16-18 humid, 18-21 muggy, 21+ oppressive",
        "rh_mean_daylight": "mean relative humidity over daylight hours, 0-1",
        "muggy_daylight_hours_yr": "daylight hours per year with dew point >= 18 C",
        "comfort_hours_dry_yr": "comfort_hours_yr counting only hours with dew point < 16 C: comfortable AND not humid",
        "precip_mm_yr": "THE RAIN COLUMNS: precipitation per year, mm, raw ERA5 (not the comfort penalty)",
        "wet_days_yr": "local days per year with >= {wet_day_mm:g} mm, the climatological 'rain day'",
        "rain_hours_yr": "hours per year with >= {light_mm_h:g} mm/h; heavy_rain_hours_yr >= {heavy_mm_h:g} mm/h; rain_daylight_hours_yr only in daylight",
        "sunshine_hours_yr": "THE SUNSHINE COLUMNS: hours of direct sun per year, estimated from ERA5 direct radiation (not measured)",
        "sunshine_fraction": "sunshine_hours_yr / the hours the sun could have shone, 0-1",
        "clear_days_yr": "days per year with >= {clear_day:.0%} of possible sunshine (ясные/despejados); sunny_days_yr >= {sunny_day:.0%}; overcast_days_yr < {overcast_day:.0%}",
    },
    "sensitivity": {
        "baseline": "the city's rank under the published scoring. Each other variant column is its rank under that one change.",
        "rank_volatility": "spread of rank across the variants. High = the answer depends on which scoring choices you accept.",
        "rank_median": "median rank across the variants",
    },
    "sensitivity_summary": {
        "variant": "one row per sweep variant",
        "kendall_tau_vs_baseline": "rank agreement with the baseline, 1 = identical ordering",
    },
    "utci_histogram": {
        "month": "calendar month, local time, 1-12",
        "light": "'day' (sun above the horizon), 'twilight' (civil twilight, -6..0 deg) or 'night'. light IN ('day','twilight') is exactly the daylight the published metrics count.",
        "dewpoint_class": "'dry' (<10 C), 'mild' (10-16), 'humid' (16-18), 'muggy' (18-21), 'oppressive' (>=21)",
        "utci_bin": "integer degrees C; the bin holds hours with UTCI in [utci_bin, utci_bin+1)",
        "hours": "hours per year in this cell",
        "hours_rain_adj": "the same hours after the rain penalty (x0.3 light rain, x0 heavy). Multiply THIS by a comfort weight.",
        "utci_mean_c": "rain-weighted mean UTCI of the hours in the cell. SUM(hours_rain_adj * comfort_weight(utci_mean_c, ...)) reproduces the published comfort hours exactly for any whole-degree band.",
        "dewpoint_mean_c": "mean dew point of the hours in the cell",
    },
    "hourly_profile": {
        "hour_local": "local wall-clock hour, 0-23",
        "hours": "hours per year in this month-hour cell (about 30)",
        "day_hours": "of those, hours with the sun up; twilight_hours and night_hours likewise",
        "utci_mean_c": "mean UTCI; utci_p10_c and utci_p90_c are the 10th and 90th percentiles",
        "dewpoint_mean_c": "mean dew point, degrees C",
        "rh_mean": "mean relative humidity, 0-1",
        "muggy_hours": "hours per year with dew point >= 18 C",
        "comfort_hours_all": "comfortable hours per year in this cell, day or night, baseline band",
        "comfort_hours": "the same counting daylight only (sums to rankings.comfort_hours_yr)",
        "comfort_hours_sun": "daylight comfort hours at full sun; comfort_hours_shade at full shade",
    },
    "yearly": {
        "year": "calendar year, local time",
        "hours": "hours in the record that year",
        "comfort_hours": "daylight comfort hours that year; comfort_hours_all includes the night",
        "utci_mean_daylight_c": "mean daylight UTCI that year",
        "dewpoint_mean_daylight_c": "mean daylight dew point that year, degrees C",
        "muggy_daylight_hours": "daylight hours with dew point >= 18 C that year",
        "precip_mm": "precipitation that year, mm; wet_days, rain_hours, heavy_rain_hours and rain_daylight_hours as in rankings' *_yr columns",
        "sunshine_hours": "hours of direct sun that year; possible_sunshine_hours, clear_days, sunny_days, overcast_days as in rankings",
    },
    "monthly": {
        "year": "calendar year, local time; month 1-12",
        "comfort_hours": "daylight comfort hours in that month of that year; comfort_hours_all includes the night. Summed over months it equals yearly",
        "utci_mean_daylight_c": "mean daylight UTCI that month; dewpoint_mean_daylight_c likewise",
        "cold_daylight_hours": "daylight hours below the band's cold_full knot (too cold for full comfort)",
        "hot_daylight_hours": "daylight hours above the band's warm_full knot (too hot for full comfort)",
        "precip_mm": "precipitation that month, mm; wet_days (days >= {wet_day_mm:g} mm), rain_hours, heavy_rain_hours, rain_daylight_hours likewise. AVG over years for a typical month",
        "sunshine_hours": "hours of direct sun that month, out of possible_sunshine_hours; clear_days, sunny_days, overcast_days as in rankings. AVG over years for a typical month",
    },
    "air_monthly": {
        "year": "calendar year, UTC days; month 1-12. {air_start}-{air_end}. AVG over years for a typical month",
        "dust_aod": "THE DUST COLUMN (calima, harmattan, Saharan / Gobi dust): mean dust aerosol optical depth at 550 nm that month, unitless. Column-integrated: it also sees dust passing aloft that never reaches the ground",
        "max_day_dust_aod": "the worst single day's mean dust AOD that month",
        "dust_days": "days that month with daily-mean dust AOD >= {dust_aod_day:g}, a visibly dusty sky. Dust that reaches the ground shows in pm10_spike_days too",
        "pm10_spike_days": "days with surface PM10 at least {pm10_spike_x:g}x the city's own median day: ground-level episodes (calima reaching the street, harmattan, smog, smoke)",
        "pm10_index": "mean surface PM10 that month / the city's long-run mean; 1.5 = 50% dirtier than usual. pm25_index likewise for PM2.5 (smog seasons). RELATIVE ONLY: no concentrations are published, because EAC4's are biased high (2-3x in China and India). Never compare cities' air with these; for that the only number is rankings.pm25_ugm3",
        "n_days": "days with data that month",
    },
    "comfort_profiles": {
        "profile": "'walking' (the baseline), 'sitting', 'running'; the four knots of each trapezoid",
    },
    "scoring_config": {
        "name": "every knob of the pipeline run, dotted (comfort.band.cold_full, exposure.sun_fraction, period.start_year, generated_on, ...)",
    },
}

_TABLE_INTRO = {
    "rankings": "one row per city. The published numbers: read these first, and always for anything they already answer.",
    "sensitivity": 'one row per city: the rank recomputed under {n_variants} scoring variants (band_warm_+2C, band_cool_-2C, daylight_sunrise_0deg, aq_penalty_off, rain_penalty_off, evenness_shannon, elevation_correction_off, profile_sitting, profile_running, exposure_0/0.25/0.75/1, metric_fraction, metric_raw_hours, metric_worst_month). Columns with non-identifier characters need double quotes: "band_warm_+2C".',
    "sensitivity_summary": "one row per variant: how much the whole ranking moved.",
    "utci_histogram": "the hourly record, aggregated: one row per city x month x light x dewpoint_class x 1 C UTCI bin, hours per year. Rebuilds the ranking under ANY whole-degree comfort band, by day or by night, with or without a humidity filter.",
    "hourly_profile": "one row per city x month x local hour: what a typical hour of that month is like. Answers 'best time of day', 'are evenings pleasant', diurnal shape.",
    "yearly": "one row per city x year ({start_year}-{end_year}): year-to-year variability, and the only way to ask whether a city has changed. Fifteen points: test any trend against the year-to-year spread (recipe e).",
    "monthly": "one row per city x year x month: the yearly table split by month, so a change can be placed in a season. Milder winters and hotter summers can cancel in the annual total. Also the place for rain and sunshine by month (recipe f).",
    "air_monthly": "one row per city x year x month of air quality from the CAMS EAC4 reanalysis: dust, PM10 spike days, and PM10 / PM2.5 relative to the city's own average. NOT part of the ranking. Answers 'when is the calima', 'which months have dust', 'when is the smog season' (recipe g).",
    "comfort_profiles": "the trapezoid knots of the named activity profiles.",
    "scoring_config": "name/value pairs describing the run that produced all of the above.",
}


def _describe(table: str) -> list[tuple[str, str]]:
    try:
        rows = _connection().execute(f"DESCRIBE {table}").fetchall()
    except (QueryError, duckdb.Error):
        return []
    return [(r[0], r[1]) for r in rows]


def _render_table(table: str, c: dict) -> str:
    columns = _describe(table)
    if not columns:
        return ""
    notes = NOTES.get(table, {})
    lines = [f"{table} — {_TABLE_INTRO[table].format(**c)}"]
    plain: list[str] = []
    seen_month = False
    for name, _ in columns:
        if re.fullmatch(r"month_(0[2-9]|1[0-2])_hours", name):
            continue  # month_01_hours' note covers them
        if name in notes:
            if plain:
                lines.append("  " + ", ".join(plain))
                plain = []
            lines.append(f"  {name:<24s} {notes[name].format(**c)}")
            seen_month = seen_month or name == "month_01_hours"
        else:
            plain.append(name)
    if plain:
        lines.append("  " + ", ".join(plain))
    return "\n".join(lines)


_RECIPES = """\
Macros (already defined, use them in SELECT):
  comfort_weight(utci, cold_zero, cold_full, warm_full, warm_zero) -> 0..1, the trapezoid
  baseline_weight(utci) -> comfort_weight with the baseline band ({cold_zero}/{cold_full}/{warm_full}/{warm_zero} C, '{profile}')

Recipes:

-- (a) Rank a country under a custom band (here 2 C warmer than baseline), composite rebuilt.
--     Whole-degree knots are exact; fractional knots are within ~0.5%. Fill all 12 months
--     before evenness: polar cities have months with no daylight rows.
WITH monthly AS (
  SELECT city_id, month, SUM(hours_rain_adj * comfort_weight(utci_mean_c, {cz2}, {cf2}, {wf2}, {wz2})) AS comfort
  FROM utci_histogram WHERE light IN ('day', 'twilight') GROUP BY 1, 2),
filled AS (
  SELECT r.city_id, m.month, COALESCE(x.comfort, 0) AS comfort
  FROM rankings r CROSS JOIN range(1, 13) AS m(month)
  LEFT JOIN monthly x ON x.city_id = r.city_id AND x.month = m.month
  WHERE r.country = 'United States' AND r.rank IS NOT NULL),
city AS (
  SELECT city_id, SUM(comfort) AS comfort_hours_yr, MIN(comfort) AS worst_month_hours,
         greatest(0, 1 - stddev_pop(comfort) / NULLIF(avg(comfort), 0)) AS evenness_factor
  FROM filled GROUP BY 1)
SELECT r.name, r.rank AS published_rank, r.comfort_hours_yr AS published_hours,
       c.comfort_hours_yr, c.worst_month_hours,
       c.comfort_hours_yr * c.evenness_factor * r.aq_factor AS composite
FROM city c JOIN rankings r USING (city_id) ORDER BY composite DESC LIMIT 20;

-- (b) A night-time index: comfortable hours after dark, baseline band.
SELECT r.name, r.country, r.comfort_hours_night_yr, r.night_hours_yr, r.comfort_hours_yr
FROM rankings r WHERE r.rank IS NOT NULL ORDER BY comfort_hours_night_yr DESC LIMIT 15;
-- or by month / custom band from the histogram:
SELECT h.month, SUM(h.hours_rain_adj * baseline_weight(h.utci_mean_c)) AS night_comfort
FROM utci_histogram h JOIN rankings r USING (city_id)
WHERE r.name = 'Miami' AND h.light = 'night' GROUP BY 1 ORDER BY 1;

-- (c) Best time of day: Miami in July, hour by hour (24 rows).
SELECT hour_local, round(utci_mean_c, 1) AS utci_c, round(utci_p90_c, 1) AS utci_p90_c,
       round(comfort_hours_all / hours, 2) AS share_of_days_comfortable,
       round(dewpoint_mean_c, 1) AS dewpoint_c
FROM hourly_profile p JOIN rankings r USING (city_id)
WHERE r.name = 'Miami' AND p.month = 7 ORDER BY 1;

-- (d) Comfortable year-round AND not humid: daylight comfort with dew point under 16 C,
--     ranked by the worst month so 'year-round' means the floor, not the total.
WITH monthly AS (
  SELECT city_id, month, SUM(hours_rain_adj * baseline_weight(utci_mean_c)) AS dry_comfort
  FROM utci_histogram
  WHERE light IN ('day', 'twilight') AND dewpoint_class IN ('dry', 'mild') GROUP BY 1, 2),
filled AS (
  SELECT r.city_id, m.month, COALESCE(x.dry_comfort, 0) AS dry_comfort
  FROM rankings r CROSS JOIN range(1, 13) AS m(month)
  LEFT JOIN monthly x ON x.city_id = r.city_id AND x.month = m.month WHERE r.rank IS NOT NULL)
SELECT r.name, r.country, round(SUM(f.dry_comfort)) AS dry_comfort_hours_yr,
       round(MIN(f.dry_comfort)) AS worst_month, round(r.dewpoint_mean_daylight_c, 1) AS dewpoint_c,
       round(r.muggy_daylight_hours_yr) AS muggy_hours
FROM filled f JOIN rankings r USING (city_id) GROUP BY ALL ORDER BY worst_month DESC LIMIT 15;

-- (e) Has a city changed? Trend per decade by season, with a t-statistic.
--     |t| below ~2.2 (p ~ 0.05 at 15 years) is indistinguishable from year-to-year noise.
--     Seasons are meteorological (DJF = Dec-Feb); flip the labels south of the equator.
WITH s AS (
  SELECT m.year,
         CASE WHEN m.month IN (12, 1, 2) THEN 'DJF' WHEN m.month IN (3, 4, 5) THEN 'MAM'
              WHEN m.month IN (6, 7, 8) THEN 'JJA' ELSE 'SON' END AS season,
         SUM(m.comfort_hours) AS comfort, SUM(m.cold_daylight_hours) AS cold,
         SUM(m.hot_daylight_hours) AS hot, AVG(m.utci_mean_daylight_c) AS utci
  FROM monthly m JOIN rankings r USING (city_id) WHERE r.name = 'Madrid' GROUP BY ALL)
SELECT season, round(avg(comfort)) AS comfort_hours, round(stddev(comfort)) AS year_to_year_sd,
       round(10 * regr_slope(comfort, year)) AS comfort_per_decade,
       round(sign(regr_slope(comfort, year)) * sqrt(regr_r2(comfort, year) * (count(*) - 2)
             / (1 - regr_r2(comfort, year))), 1) AS t_comfort,
       round(10 * regr_slope(cold, year)) AS cold_per_decade,
       round(10 * regr_slope(hot, year)) AS hot_per_decade,
       round(10 * regr_slope(utci, year), 2) AS utci_c_per_decade,
       round(sign(regr_slope(utci, year)) * sqrt(regr_r2(utci, year) * (count(*) - 2)
             / (1 - regr_r2(utci, year))), 1) AS t_utci
FROM s GROUP BY 1 ORDER BY 1;
-- The whole year: the same over `yearly` without the season column. Alias both sides:
-- rankings also has utci_mean_daylight_c and dewpoint_mean_daylight_c.

-- (f) Which of two cities is rainier, or sunnier? The annual figures are in rankings; by month,
--     average monthly over the years. Put the year-to-year spread beside any difference.
SELECT r.name, round(r.precip_mm_yr) AS mm_yr, round(r.wet_days_yr) AS wet_days_yr,
       round(r.rain_daylight_hours_yr) AS rainy_daylight_hours_yr,
       round(r.sunshine_hours_yr) AS sunshine_hours_yr, round(r.clear_days_yr) AS clear_days_yr,
       round(r.overcast_days_yr) AS overcast_days_yr
FROM rankings r WHERE (strip_accents(r.name) ILIKE '%oviedo%' OR strip_accents(r.name) ILIKE '%gijon%');
SELECT r.name, m.month, round(avg(m.precip_mm)) AS mm, round(avg(m.wet_days), 1) AS wet_days,
       round(stddev(m.wet_days), 1) AS wet_days_sd, round(avg(m.sunshine_hours)) AS sunshine_hours,
       round(avg(m.clear_days), 1) AS clear_days
FROM monthly m JOIN rankings r USING (city_id)
WHERE (strip_accents(r.name) ILIKE '%oviedo%' OR strip_accents(r.name) ILIKE '%gijon%') GROUP BY ALL ORDER BY 2, 1;
{air_recipe}
What this data cannot answer: individual hours or dates (only climatological aggregates
{start_year}-{end_year}), anything after {end_year}, anything before {start_year} (no older baseline to
compare against), forecasts, a custom band restricted to one hour of the day
(the histogram has no hour; the profile has no bin), custom bands at full sun or full shade
(the histogram is at half-sun exposure; use sensitivity.exposure_* or the profile's sun/shade
columns), streaks other than the published longest_bad_streak_days, cities not in the list.
Night-time 'shade' is not meaningful and is not offered. Humidity is ERA5's 2 m dew point over a
~31 km cell, so coastal and lakeside cities can be more humid than their cell. Rain is ERA5's
total precipitation over the same cell: it drizzles too often, so wet-day counts run above
station figures; compare cities with each other, not with a weather station. Sunshine is
estimated from ERA5's direct beam against a clear-sky model: typically within ~10% of station
normals, so a smaller gap between two cities is a tie; ERA5 misses coastal low cloud, so foggy
coasts (Lima, the Cantabrian coast) come out much too sunny. Air quality (air_monthly) is CAMS
EAC4 on a ~80 km grid: it times dust episodes and smog seasons well but smears one city's
traffic over its cell, and a coastal city's cell can be mostly sea."""

_AIR_RECIPE = """
-- (g) When is the dust (calima), or the smog? By month, averaged over the years, with the
--     spread: one strong episode can carry a month in a single year.
SELECT a.month, round(avg(a.dust_days), 1) AS dust_days, round(stddev(a.dust_days), 1) AS dust_days_sd,
       round(avg(a.dust_aod), 2) AS dust_aod, round(max(a.max_day_dust_aod), 2) AS worst_day_aod,
       round(avg(a.pm10_spike_days), 1) AS pm10_spike_days, round(avg(a.pm25_index), 2) AS pm25_index
FROM air_monthly a JOIN rankings r USING (city_id)
WHERE strip_accents(r.name) ILIKE '%palmas de gran canaria%' GROUP BY 1 ORDER BY 1;
"""


@lru_cache(maxsize=1)
def schema() -> str:
    """What the model is told about the data. Rendered from DuckDB + NOTES."""
    c = counts()
    b = c["band"]
    header = (
        f"Data: {c['n_cities']} cities with population >= {c['min_population']:,} "
        f"({c['n_ranked']} ranked, the rest "
        f"reference rows), UTCI computed hourly from ERA5 reanalysis {c['start_year']}-{c['end_year']}"
        + (f", exported {c['generated_on']}" if c["generated_on"] else "")
        + f". Baseline: '{c['profile']}' comfort band {b['cold_zero']:g}/{b['cold_full']:g}/"
        f"{b['warm_full']:g}/{b['warm_zero']:g} C (zero / full / full / zero comfort, linear between), "
        "half-sun exposure, daylight = solar elevation above -6 deg, rain-penalised hours, "
        "PM2.5 as a city-level multiplier."
    )
    tables = [
        _render_table(t, c)
        for t in (
            "rankings",
            "sensitivity",
            "sensitivity_summary",
            "utci_histogram",
            "hourly_profile",
            "yearly",
            "monthly",
            "air_monthly",
            "comfort_profiles",
            "scoring_config",
        )
    ]
    tables = [t for t in tables if t]
    if not tables:  # no data on disk: the notes alone, so the prompt still reads
        tables = [
            f"{name} — " + "; ".join(f"{k}: {v}" for k, v in notes.items())
            for name, notes in NOTES.items()
        ]
    parts = [header, "\n\n".join(tables)]
    if c["has_agent_tables"]:
        parts.append(
            _RECIPES.format(
                cold_zero=b["cold_zero"],
                cold_full=b["cold_full"],
                warm_full=b["warm_full"],
                warm_zero=b["warm_zero"],
                cz2=b["cold_zero"] + 2,
                cf2=b["cold_full"] + 2,
                wf2=b["warm_full"] + 2,
                wz2=b["warm_zero"] + 2,
                profile=c["profile"],
                start_year=c["start_year"],
                end_year=c["end_year"],
                air_recipe=_AIR_RECIPE.format(**c) if c["has_air"] else "",
            )
        )
    return "\n\n".join(parts) + "\n"
