import unittest

from backend.train_quantile_lightgbm import _distribution_table, _interval_metrics


class QuantileLightGbmTest(unittest.TestCase):
    def test_distribution_table_uses_group_values(self):
        import numpy as np

        table = _distribution_table(
            np,
            np.asarray([0, 0, 0, 1, 1], dtype=np.int64),
            np.asarray([0, 5, 10, 20, 30], dtype=np.float32),
            3,
        )
        self.assertAlmostEqual(float(table[0, 0]), 5.0)
        self.assertAlmostEqual(float(table[0, 3]), 5.0)
        self.assertAlmostEqual(float(table[1, 0]), 25.0)
        self.assertAlmostEqual(float(table[2, 0]), 13.0)

    def test_interval_metrics_reports_coverage_and_crossing_safely(self):
        import numpy as np

        actual = np.asarray([1.0, 5.0, 10.0])
        result = _interval_metrics(
            np, actual,
            np.asarray([2.0, 6.0, 12.0]),
            np.asarray([1.0, 5.0, 10.0]),
            np.asarray([0.0, 4.0, 8.0]),
        )
        self.assertEqual(result["coverage80"], 1.0)
        self.assertEqual(result["medianMetrics"]["mae"], 0.0)


if __name__ == "__main__":
    unittest.main()
