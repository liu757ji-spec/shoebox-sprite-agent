import unittest
from decimal import Decimal

from app import parse_amount, parse_csv_text, reconcile, render_report, run_pipeline


class ShoeboxTest(unittest.TestCase):
    def test_parse_amount(self):
        self.assertEqual(parse_amount("$1,234.50"), Decimal("1234.50"))
        self.assertIsNone(parse_amount(""))
        self.assertIsNone(parse_amount("n/a"))

    def test_dedupe_across_exports(self):
        a = parse_csv_text("date,vendor,amount\n2026-12-03,USPS,42.10\n", "a.csv")
        b = parse_csv_text("transaction_date,merchant,total\n2026-12-03,USPS,$42.10\n", "b.csv")
        report = reconcile([a, b])
        self.assertEqual(len(report.receipts), 1)
        self.assertEqual(len(report.duplicates), 1)
        self.assertEqual(report.total, Decimal("42.10"))

    def test_sample_pipeline(self):
        report, origin, status = run_pipeline()
        self.assertEqual(status["mode"], "sample")
        self.assertGreater(len(report.receipts), 10)
        self.assertEqual(len(report.duplicates), 1)  # USPS 42.10 in both files
        self.assertEqual(report.unparsed_rows, 1)    # the broken row
        self.assertIn("Shoebox reconciliation", render_report(report, origin))
        self.assertTrue(any("Outlier" in n for n in report.anomalies()))


if __name__ == "__main__":
    unittest.main()
