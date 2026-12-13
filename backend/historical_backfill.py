"""Audit, validate and idempotently backfill Ecowitt daily summaries.

Forecast reference: Open-Meteo Previous Runs, best_match, fixed 24-hour lead.
Run inside the backend container. Without --write this performs no DB writes.
Downloaded responses and the audit report are saved under --cache-dir.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
from statistics import mean
import sys

import httpx
from influxdb_client import Point

import config
import db
import import_historical
import settings_store
from forecast import microclimate

URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
VARIABLES = ["temperature_2m", "precipitation_probability", "precipitation",
             "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m"]


def finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def aggregate_forecast(raw):
    """Only aggregate complete local days; null model fields stay missing."""
    hourly = raw.get("hourly") or {}
    groups = defaultdict(list)
    for i, timestamp in enumerate(hourly.get("time") or []):
        groups[timestamp[:10]].append(i)
    result = {}
    for day, indices in groups.items():
        if len(indices) < 23:
            continue
        row = {}
        for var, fields in [("temperature_2m", (("tmax", max), ("tmin", min))),
                            ("precipitation_probability", (("precip_prob", max),)),
                            ("precipitation", (("precip_sum", sum),)),
                            ("wind_speed_10m", (("wind_max", max),)),
                            ("wind_gusts_10m", (("gust_max", max),))]:
            values = hourly.get(var + "_previous_day1") or []
            selected = [values[i] for i in indices if i < len(values) and finite(values[i])]
            if len(selected) != len(indices):
                continue
            for field, fn in fields:
                row[field] = round(fn(selected), 3)
        # Use the forecast direction at the strongest gust hour to classify
        # gust corrections; never average angles linearly across north.
        gusts = hourly.get("wind_gusts_10m_previous_day1") or []
        directions = hourly.get("wind_direction_10m_previous_day1") or []
        valid = [i for i in indices if i < len(gusts) and i < len(directions)
                 and finite(gusts[i]) and finite(directions[i])]
        if len(valid) == len(indices):
            row["wind_dir"] = directions[max(valid, key=lambda i: gusts[i])]
        if row:
            result[day] = row
    return result


def fetch_history(site, start, end, cache):
    result = {}
    current = start
    identity = hashlib.sha256(json.dumps(
        {k: site[k] for k in ("latitude", "longitude", "timezone")}, sort_keys=True
    ).encode()).hexdigest()[:12]
    with httpx.Client(timeout=90) as client:
        while current <= end:
            stop = min(end, current + timedelta(days=89))
            path = cache / f"previous24h-{identity}-{current}-{stop}.json"
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8"))
            else:
                params = {"latitude": site["latitude"], "longitude": site["longitude"],
                          "timezone": site["timezone"], "start_date": str(current),
                          "end_date": str(stop), "wind_speed_unit": "kmh",
                          "hourly": ",".join(v + "_previous_day1" for v in VARIABLES)}
                response = client.get(URL, params=params)
                response.raise_for_status()
                raw = response.json()
                path.write_text(json.dumps(raw), encoding="utf-8")
            values = aggregate_forecast(raw)
            result.update(values)
            print(f"Forecast {current}..{stop}: {len(values)} days", flush=True)
            current = stop + timedelta(days=1)
    return result


MAX_ROW_GAP = timedelta(hours=25)


def export_day(ts: datetime) -> str:
    """Calendar day a daily Ecowitt export row summarises.

    Ecowitt's daily export cuts days at 00:00 UTC and stamps each row with the
    start of that period in station time (21:00 the evening before in
    Argentina). The UTC date of the stamp is therefore the day the row
    describes. Checked against Open-Meteo: Tmax correlates 0.95 with this day
    and 0.76 with the station-local date of the stamp.
    """
    return ts.astimezone(timezone.utc).date().isoformat()


def rain_from_yearly(rows):
    """Day totals from the running yearly counter, keyed like export_day().

    A day is left out after a gap in the export (the difference would span
    several days). A counter that drops is a yearly reset: the new reading is
    the total since the reset.
    """
    result, previous = {}, None
    for row in sorted(rows, key=lambda r: r["ts"]):
        yearly = row["fields"].get("rain_yearly")
        if not finite(yearly):
            previous = None
            continue
        if previous is not None and row["ts"] - previous[0] <= MAX_ROW_GAP:
            delta = yearly - previous[1]
            result[export_day(row["ts"])] = round(yearly if delta < 0 else delta, 1)
        previous = (row["ts"], yearly)
    return result


def read_export(path, site):
    # The existing parser's timezone comes from config. Scope this override to
    # the import operation; no global configuration is persisted.
    old_timezone = config.TIMEZONE
    config.TIMEZONE = site["timezone"]
    try:
        rows = import_historical.rows_from_ecowitt(str(path))
    finally:
        config.TIMEZONE = old_timezone
    if not any(finite(r["fields"].get("rain_yearly")) for r in rows):
        raise ValueError("Export has no yearly rain column; the daily column double-counts rain")
    rain = rain_from_yearly(rows)
    result, rejected = {}, []
    for row in rows:
        day = export_day(row["ts"])
        f = row["fields"]
        lo, hi = f.get("temperature_outdoor_min"), f.get("temperature_outdoor_max")
        if not finite(lo) or not finite(hi) or not -60 <= lo <= hi <= 60:
            rejected.append(day)
            continue
        values = {"tmax": hi, "tmin": lo, "rain": rain.get(day),
                  "gust_max": f.get("wind_gust"), "wind_mean": f.get("wind_speed"),
                  "temperature_mean": f.get("temperature_outdoor"),
                  "humidity": f.get("humidity_outdoor"),
                  "pressure": f.get("pressure_relative")}
        if day in result:
            raise ValueError(f"Duplicate date in export: {day}")
        result[day] = {k: v for k, v in values.items() if finite(v) and
                       (k not in ("rain", "gust_max", "wind_mean") or v >= 0)}
    if not result:
        raise ValueError("No valid daily temperature rows in export")
    return result, rejected


def evaluate(measured, forecast, site_id):
    today = db.local_day(datetime.now(timezone.utc), site_id)
    days = sorted(d for d in measured if d in forecast and d < today
                  and all(finite(measured[d].get(k)) and finite(forecast[d].get(k))
                          for k in ("tmax", "tmin")))
    if len(days) < 150:
        raise ValueError(f"Need at least 150 paired days; found {len(days)}")
    test_days = days[-60:]
    cutoff = date.fromisoformat(test_days[0])
    outputs = {}
    for window in (120, 400, 1096, 1827):
        train = [d for d in days if date.fromisoformat(d) < cutoff and
                 date.fromisoformat(d) >= cutoff - timedelta(days=window)]
        model = microclimate.build_model({d: measured[d] for d in train},
                                        {d: forecast[d] for d in train}, site_id)
        errors = defaultdict(list)
        for day in test_days:
            f, m = forecast[day], measured[day]
            base = {"date": day, "temp_max": f.get("tmax"), "temp_min": f.get("tmin"),
                    "precip_prob": f.get("precip_prob"), "wind_max": f.get("wind_max"),
                    "gust_max": f.get("gust_max"), "wind_dir": f.get("wind_dir")}
            corrected, _ = microclimate.apply(base, model if model.get("active") else {})
            for field, api_name in (("tmax", "temp_max"), ("tmin", "temp_min"), ("gust_max", "gust_max")):
                if finite(m.get(field)) and finite(f.get(field)):
                    errors[field + "_raw"].append(abs(m[field] - f[field]))
                    errors[field + "_corrected"].append(abs(m[field] - corrected.get(api_name, f[field])))
        outputs[str(window)] = {"training_days": len(train),
                               "metrics": {k: round(mean(v), 4) for k, v in errors.items()}}
    return {"test_start": test_days[0], "test_end": test_days[-1], "test_days": len(test_days),
            "paired_days": len(days), "windows": outputs}


def write_history(measured, forecast, site_id):
    groups = []
    for day, fields in sorted(measured.items()):
        point = (Point("station_daily_v2").tag("site_id", site_id)
                 .tag("source", "ecowitt_daily_v2").tag("target_date", day)
                 .time(datetime.fromisoformat(day).replace(tzinfo=timezone.utc)))
        for key, value in fields.items():
            if finite(value): point.field(key, float(value))
        groups.append(point)
    for i in range(0, len(groups), 250):
        db.write_points(config.BUCKET_WEATHER, groups[i:i + 250])
    weather_count = len(groups)
    groups = []
    mapping = {"tmax": "temp_max", "tmin": "temp_min"}
    for day, fields in sorted(forecast.items()):
        point = (Point("forecast_daily_v2").tag("site_id", site_id).tag("lead_days", "1")
                 .tag("source", "previous_runs_24h").tag("target_date", day)
                 .time(datetime.fromisoformat(day).replace(tzinfo=timezone.utc)))
        for key, value in fields.items():
            if finite(value):
                # Match the live archive schema in existing InfluxDB shards.
                point.field(mapping.get(key, key), int(value) if key in ("wind_dir", "precip_prob") else float(value))
        groups.append(point)
    for i in range(0, len(groups), 250):
        db.write_points(config.BUCKET_FORECASTS, groups[i:i + 250])
    return {"weather_days": weather_count, "forecast_days": len(groups)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", required=True)
    parser.add_argument("--site", required=True)
    parser.add_argument("--cache-dir", required=True)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    site = next((s for s in settings_store.sites() if s["site_id"] == args.site), None)
    if not site: raise ValueError("Unknown site")
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    historic, rejected = read_export(Path(args.export), site)
    print(f"Export: {len(historic)} days, {min(historic)}..{max(historic)}, rejected {len(rejected)}", flush=True)
    live = microclimate._measured_daily(args.site)
    measured = dict(historic)
    for day, values in live.items():
        measured[day] = {**measured.get(day, {}), **{k: v for k, v in values.items() if finite(v)}}
    end = datetime.now(db.site_tz(args.site)[1]).date() - timedelta(days=1)
    forecast = fetch_history(site, date(2024, 1, 1), end, cache)
    # Live archived probabilities have a declared lead-day tag; historical
    # stitched imports are excluded by _forecast_daily.
    existing = microclimate._forecast_daily(args.site)
    for day, values in existing.items():
        forecast[day] = {**values, **forecast.get(day, {})}
    report = {"source": Path(args.export).name, "site": args.site,
              "export_days": len(historic), "export_start": min(historic), "export_end": max(historic),
              "rejected_dates": rejected,
              "validation": evaluate(measured, forecast, args.site),
              "forecast_field_days": {key: sum(finite(r.get(key)) for r in forecast.values())
                                      for key in ("tmax", "tmin", "gust_max", "precip_prob")}}
    print(json.dumps(report, indent=2), flush=True)
    if args.write:
        # Persist only the true previous-run fields; never relabel legacy/live
        # probabilities as fixed-24h data.
        verified = fetch_history(site, date(2024, 1, 1), end, cache)
        report["written"] = write_history(historic, verified, args.site)
    (cache / "audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Report:", cache / "audit.json", flush=True)


if __name__ == "__main__":
    main()
