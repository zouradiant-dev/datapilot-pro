"""Recalculate the three introductory amounts from DataPilot's public invoice CSV."""

import argparse
import csv
from datetime import date
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Root of the DataPilot Pro checkout")
    args = parser.parse_args()
    fixture = args.checkout / "tests/fixtures/semantics/invoices.csv"
    with fixture.open(encoding="utf-8-sig", newline="") as stream:
        invoices = list(csv.DictReader(stream))
    cases = [
        ("September, paid", "2025-09-01", "2025-10-01", True, 40000),
        ("October, paid", "2025-10-01", "2025-11-01", True, 30000),
        ("October, including unpaid", "2025-10-01", "2025-11-01", False, 80000),
        ("October through November 1, paid", "2025-10-01", "2025-11-02", True, 129900),
    ]
    for label, start, end, paid_only, expected_cents in cases:
        first, limit = date.fromisoformat(start), date.fromisoformat(end)
        total = sum(
            int(row["amount_cents"])
            for row in invoices
            if row["currency"] == "CNY"
            and first <= date.fromisoformat(row["invoice_date"]) < limit
            and (not paid_only or row["payment_status"] == "paid")
        )
        if total != expected_cents:
            raise SystemExit(f"{label}: expected {expected_cents} cents; observed {total}")
        print(f"{label}: {total // 100}.{total % 100:02d} CNY")


if __name__ == "__main__":
    main()
