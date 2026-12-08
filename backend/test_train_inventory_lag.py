from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from backend.train_inventory_lag import inspect_inventory, write_report


class InventoryLagReadinessTest(unittest.TestCase):
    def _database(self, root: Path, origins: list[datetime]) -> Path:
        path = root / "inventory.sqlite3"
        moments = sorted({o + timedelta(minutes=x) for o in origins for x in (-30, -10, -5, 0, 30)})
        with closing(sqlite3.connect(path)) as db:
            db.executescript(
                """
                CREATE TABLE slots(slot TEXT PRIMARY KEY, run_id TEXT NOT NULL);
                CREATE TABLE observations(run_id TEXT, station_id TEXT);
                """
            )
            for index, moment in enumerate(moments):
                run_id = f"r{index}"
                db.execute("INSERT INTO slots VALUES(?,?)", (moment.isoformat(), run_id))
                db.executemany(
                    "INSERT INTO observations VALUES(?,?)",
                    [(run_id, "ST-1"), (run_id, "ST-2")],
                )
            db.commit()
        return path

    def test_counts_only_exact_windows_and_days(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origins = [
                datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc),
                datetime(2026, 1, 2, 1, 0, tzinfo=timezone.utc),
            ]
            result = inspect_inventory(
                self._database(root, origins), minimum_days=2, minimum_origins=2
            )
            self.assertTrue(result["readyToTrain"])
            self.assertEqual(result["inventory"]["eligibleOriginSlots"], 2)
            self.assertEqual(result["inventory"]["distinctEligibleDays"], 2)
            self.assertEqual(result["inventory"]["minimumStationRowsPerEligibleWindow"], 2)

            write_report(result, root / "report")
            self.assertTrue((root / "report" / "readiness.json").is_file())
            self.assertTrue((root / "report" / "SUMMARY.md").is_file())

    def test_reports_collecting_when_days_are_insufficient(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origins = [datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)]
            result = inspect_inventory(
                self._database(root, origins), minimum_days=14, minimum_origins=200
            )
            self.assertFalse(result["readyToTrain"])
            self.assertEqual(result["status"], "collecting")
            self.assertEqual(len(result["reasons"]), 2)


if __name__ == "__main__":
    unittest.main()
