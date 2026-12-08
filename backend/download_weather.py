"""Download hourly Gangnam weather from Open-Meteo ERA5 and normalize to SQLite."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "weather" / "weather.sqlite3"
DEFAULT_RAW_DIR = ROOT / "data" / "weather" / "raw"
BASE_URL = "https://archive-api.open-meteo.com/v1/archive"
PROVIDER = "open-meteo"
MODEL = "era5"
LATITUDE = 37.5172
LONGITUDE = 127.0473
KST = timezone(timedelta(hours=9))
VARIABLES = (
    "temperature_2m",
    "relative_humidity_2m",
    "precipitation",
    "rain",
    "snowfall",
    "weather_code",
    "wind_speed_10m",
)


class WeatherDownloadError(RuntimeError):
    pass


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_url(start_date: str, end_date: str) -> str:
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "start_date": start_date,
        "end_date": end_date,
        "hourly": ",".join(VARIABLES),
        "timezone": "Asia/Seoul",
        "wind_speed_unit": "ms",
        "models": MODEL,
    }
    return f"{BASE_URL}?{urlencode(params)}"


def fetch(url: str, timeout: int = 60) -> bytes:
    for attempt in range(1, 4):
        try:
            request = Request(url, headers={"User-Agent": "seoul-bike-weather/1.0"})
            with urlopen(request, timeout=timeout) as response:
                payload = response.read(20_000_001)
            if len(payload) > 20_000_000:
                raise WeatherDownloadError("weather response exceeded 20 MB")
            return payload
        except HTTPError as exc:
            exc.close()
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise WeatherDownloadError(f"weather HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError):
            pass
        if attempt < 3:
            time.sleep(2**attempt)
    raise WeatherDownloadError("weather request failed after 3 attempts")


def parse_payload(payload: bytes) -> tuple[list[tuple], dict]:
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise WeatherDownloadError("weather response is not JSON") from exc
    if not isinstance(document, dict) or document.get("error"):
        reason = document.get("reason", "invalid weather response") if isinstance(document, dict) else "invalid weather response"
        raise WeatherDownloadError(str(reason))
    hourly = document.get("hourly")
    if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
        raise WeatherDownloadError("weather response has no hourly time array")
    times = hourly["time"]
    for variable in VARIABLES:
        values = hourly.get(variable)
        if not isinstance(values, list) or len(values) != len(times):
            raise WeatherDownloadError(f"weather variable length mismatch: {variable}")
    rows = []
    for index, value in enumerate(times):
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise WeatherDownloadError(f"invalid weather timestamp: {value!r}") from exc
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=KST)
        else:
            moment = moment.astimezone(KST)
        fields = [hourly[variable][index] for variable in VARIABLES]
        rows.append((moment.isoformat(), *fields))
    metadata = {
        "latitude": document.get("latitude"),
        "longitude": document.get("longitude"),
        "elevation": document.get("elevation"),
        "timezone": document.get("timezone"),
        "utcOffsetSeconds": document.get("utc_offset_seconds"),
        "hourlyUnits": document.get("hourly_units", {}),
    }
    return rows, metadata


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS weather_imports(
          provider TEXT NOT NULL,
          model TEXT NOT NULL,
          start_date TEXT NOT NULL,
          end_date TEXT NOT NULL,
          latitude REAL NOT NULL,
          longitude REAL NOT NULL,
          downloaded_at TEXT NOT NULL,
          source_url TEXT NOT NULL,
          raw_file TEXT NOT NULL,
          sha256 TEXT NOT NULL,
          row_count INTEGER NOT NULL,
          metadata_json TEXT NOT NULL,
          PRIMARY KEY(provider, model, start_date, end_date)
        );
        CREATE TABLE IF NOT EXISTS weather_hourly(
          timestamp_kst TEXT PRIMARY KEY,
          temperature_c REAL,
          relative_humidity_pct REAL,
          precipitation_mm REAL,
          rain_mm REAL,
          snowfall_cm REAL,
          weather_code INTEGER,
          wind_speed_ms REAL,
          provider TEXT NOT NULL,
          model TEXT NOT NULL,
          imported_at TEXT NOT NULL
        );
        """
    )
    return db


def import_payload(
    payload: bytes,
    *,
    start_date: str,
    end_date: str,
    db_path: Path = DEFAULT_DB,
    raw_dir: Path = DEFAULT_RAW_DIR,
    source_url: str | None = None,
) -> dict:
    rows, metadata = parse_payload(payload)
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_name = f"{PROVIDER}_{MODEL}_{start_date}_{end_date}.json"
    raw_path = raw_dir / raw_name
    raw_path.write_bytes(payload)
    digest = sha256(payload).hexdigest()
    imported_at = _utcnow()
    url = source_url or build_url(start_date, end_date)
    with closing(connect(db_path)) as db, db:
        db.executemany(
            """
            INSERT INTO weather_hourly(
              timestamp_kst, temperature_c, relative_humidity_pct,
              precipitation_mm, rain_mm, snowfall_cm, weather_code,
              wind_speed_ms, provider, model, imported_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(timestamp_kst) DO UPDATE SET
              temperature_c=excluded.temperature_c,
              relative_humidity_pct=excluded.relative_humidity_pct,
              precipitation_mm=excluded.precipitation_mm,
              rain_mm=excluded.rain_mm,
              snowfall_cm=excluded.snowfall_cm,
              weather_code=excluded.weather_code,
              wind_speed_ms=excluded.wind_speed_ms,
              provider=excluded.provider,
              model=excluded.model,
              imported_at=excluded.imported_at
            """,
            [(*row, PROVIDER, MODEL, imported_at) for row in rows],
        )
        db.execute(
            """
            INSERT INTO weather_imports VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(provider, model, start_date, end_date) DO UPDATE SET
              latitude=excluded.latitude,
              longitude=excluded.longitude,
              downloaded_at=excluded.downloaded_at,
              source_url=excluded.source_url,
              raw_file=excluded.raw_file,
              sha256=excluded.sha256,
              row_count=excluded.row_count,
              metadata_json=excluded.metadata_json
            """,
            (
                PROVIDER, MODEL, start_date, end_date, LATITUDE, LONGITUDE,
                imported_at, url, str(raw_path.resolve()), digest, len(rows),
                json.dumps(metadata, ensure_ascii=False),
            ),
        )
    return {
        "provider": PROVIDER,
        "model": MODEL,
        "startDate": start_date,
        "endDate": end_date,
        "rows": len(rows),
        "rawFile": str(raw_path.resolve()),
        "database": str(db_path.resolve()),
        "sha256": digest,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", default="2025-10-09")
    parser.add_argument("--end-date", default="2026-10-08")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.start_date > args.end_date:
        raise SystemExit("start-date must not be after end-date")
    url = build_url(args.start_date, args.end_date)
    result = import_payload(
        fetch(url),
        start_date=args.start_date,
        end_date=args.end_date,
        db_path=args.db,
        raw_dir=args.raw_dir,
        source_url=url,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
