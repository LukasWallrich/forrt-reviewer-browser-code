#!/usr/bin/env python3
"""Concatenate several email CSVs (Tenzing schema) into one.
Usage: combine_emails.py OUT IN1 IN2 [IN3 ...]"""
import csv
import sys


def main():
    out, ins = sys.argv[1], sys.argv[2:]
    rows, fields = [], None
    for path in ins:
        try:
            with open(path, newline="", encoding="utf-8") as f:
                r = csv.DictReader(f)
                if fields is None:
                    fields = r.fieldnames
                rows.extend(r)
        except FileNotFoundError:
            print(f"  (skip missing {path})")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    print(f"Combined {len(rows)} email rows -> {out}")


if __name__ == "__main__":
    main()
