from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend.train_lightgbm import FEATURE_NAMES, WEATHER_FEATURE_NAMES, build_datasets


class LightGbmDatasetTest(unittest.TestCase):
    def test_builds_time_ordered_calendar_features_and_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "flows.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.executescript(
                    """
                    CREATE TABLE flow_imports(min_date TEXT, max_date TEXT, station_days INTEGER);
                    CREATE TABLE station_master(
                      station_id TEXT PRIMARY KEY, district TEXT
                    );
                    CREATE TABLE flows_5m(
                      station_id TEXT, service_date TEXT, minute_of_day INTEGER,
                      rentals INTEGER, returns INTEGER,
                      PRIMARY KEY(station_id, service_date, minute_of_day)
                    );
                    """
                )
                start = date(2026, 1, 1)
                end = start + timedelta(days=11)
                db.execute("INSERT INTO flow_imports VALUES(?,?,?)", (str(start), str(end), 12))
                db.execute("INSERT INTO station_master VALUES('ST-1','강남구')")
                rows = []
                for offset in range(12):
                    day = start + timedelta(days=offset)
                    for minute in range(0, 1440, 5):
                        rows.append(("ST-1", str(day), minute, 1, 2))
                db.executemany("INSERT INTO flows_5m VALUES(?,?,?,?,?)", rows)
                db.commit()
            periods = {
                "trainStart": "2026-01-01", "trainEnd": "2026-01-08",
                "validationStart": "2026-01-09", "validationEnd": "2026-01-10",
                "testStart": "2026-01-11", "testEnd": "2026-01-12",
            }
            datasets, returned, mapping, counts = build_datasets(path, periods)
            self.assertEqual(returned, periods)
            self.assertEqual(mapping, {"ST-1": 0})
            self.assertEqual(counts["train"], 8 * 47)
            self.assertEqual(datasets["test"]["X"].shape, (2 * 47, len(FEATURE_NAMES)))
            self.assertTrue((datasets["train"]["rentals"] == 6).all())
            self.assertTrue((datasets["train"]["returns"] == 12).all())
            self.assertEqual(int(datasets["train"]["X"][0, 2]), 1)

    def test_joins_origin_hour_weather_without_future_values(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "flows.sqlite3"
            weather = root / "weather.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.executescript(
                    """
                    CREATE TABLE flow_imports(min_date TEXT, max_date TEXT, station_days INTEGER);
                    CREATE TABLE station_master(station_id TEXT PRIMARY KEY, district TEXT);
                    CREATE TABLE flows_5m(
                      station_id TEXT, service_date TEXT, minute_of_day INTEGER,
                      rentals INTEGER, returns INTEGER,
                      PRIMARY KEY(station_id, service_date, minute_of_day)
                    );
                    """
                )
                start = date(2026, 1, 1)
                end = start + timedelta(days=11)
                db.execute("INSERT INTO flow_imports VALUES(?,?,?)", (str(start), str(end), 12))
                db.execute("INSERT INTO station_master VALUES('ST-1','강남구')")
                db.executemany(
                    "INSERT INTO flows_5m VALUES(?,?,?,?,?)",
                    [
                        ("ST-1", str(start + timedelta(days=offset)), minute, 0, 0)
                        for offset in range(12)
                        for minute in range(0, 1440, 5)
                    ],
                )
                db.commit()
            with closing(sqlite3.connect(weather)) as db:
                db.execute(
                    """
                    CREATE TABLE weather_hourly(
                      timestamp_kst TEXT, temperature_c REAL,
                      relative_humidity_pct REAL, precipitation_mm REAL,
                      rain_mm REAL, snowfall_cm REAL, weather_code INTEGER,
                      wind_speed_ms REAL
                    )
                    """
                )
                db.executemany(
                    "INSERT INTO weather_hourly VALUES(?,?,?,?,?,?,?,?)",
                    [
                        (
                            f"{start + timedelta(days=offset)}T{hour:02d}:00:00+09:00",
                            float(hour), 70.0, 1.0 if hour == 0 else 0.0,
                            0.0, 0.0, 61 if hour == 0 else 0, 2.0,
                        )
                        for offset in range(12)
                        for hour in range(24)
                    ],
                )
                db.commit()
            periods = {
                "trainStart": "2026-01-01", "trainEnd": "2026-01-08",
                "validationStart": "2026-01-09", "validationEnd": "2026-01-10",
                "testStart": "2026-01-11", "testEnd": "2026-01-12",
            }
            datasets, _periods, _mapping, _counts = build_datasets(
                path, periods, weather
            )
            self.assertEqual(
                datasets["train"]["X"].shape[1],
                len(FEATURE_NAMES) + len(WEATHER_FEATURE_NAMES),
            )
            first = datasets["train"]["X"][0]
            self.assertEqual(float(first[9]), 0.0)
            self.assertEqual(float(first[11]), 1.0)
            self.assertEqual(int(first[15]), 61)
            self.assertEqual(int(first[16]), 1)


if __name__ == "__main__":
    unittest.main()
