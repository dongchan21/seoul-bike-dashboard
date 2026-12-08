import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend.download_weather import WeatherDownloadError, import_payload, parse_payload


def sample_payload() -> bytes:
    return json.dumps(
        {
            "latitude": 37.5,
            "longitude": 127.0,
            "timezone": "Asia/Seoul",
            "utc_offset_seconds": 32400,
            "hourly_units": {"temperature_2m": "°C"},
            "hourly": {
                "time": ["2026-01-01T00:00", "2026-01-01T01:00"],
                "temperature_2m": [-2.0, -1.5],
                "relative_humidity_2m": [70, 72],
                "precipitation": [0.0, 0.2],
                "rain": [0.0, 0.2],
                "snowfall": [0.0, 0.0],
                "weather_code": [0, 61],
                "wind_speed_10m": [1.2, 1.5],
            },
        }
    ).encode()


class WeatherDownloadTest(unittest.TestCase):
    def test_parse_hourly_payload(self):
        rows, metadata = parse_payload(sample_payload())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], "2026-01-01T00:00:00+09:00")
        self.assertEqual(rows[1][3], 0.2)
        self.assertEqual(metadata["timezone"], "Asia/Seoul")

    def test_rejects_mismatched_arrays(self):
        document = json.loads(sample_payload())
        document["hourly"]["rain"] = [0.0]
        with self.assertRaises(WeatherDownloadError):
            parse_payload(json.dumps(document).encode())

    def test_import_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database = root / "weather.sqlite3"
            raw = root / "raw"
            for _ in range(2):
                result = import_payload(
                    sample_payload(),
                    start_date="2026-01-01",
                    end_date="2026-01-01",
                    db_path=database,
                    raw_dir=raw,
                )
            self.assertEqual(result["rows"], 2)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM weather_hourly").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM weather_imports").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
