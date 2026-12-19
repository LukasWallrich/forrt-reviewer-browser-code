#!/usr/bin/env python3
"""Concatenate the FORRT seed and the extra-sources seed, de-duplicating by
ORCID (FORRT rows win, since they carry richer FORRT project/role context).
People who removed themselves (notice/removed_orcids.csv) are left out, so no
later stage fetches or profiles them again.
Usage: merge_seeds.py FORRT_SEED EXTRA_SEED OUT"""
import csv
import sys
from pathlib import Path

REMOVED = Path("notice/removed_orcids.csv")


def norm(o):
    return (o or "").strip().upper().replace("HTTPS://ORCID.ORG/", "")


def main():
    forrt, extra, out = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(forrt, newline="", encoding="utf-8") as f:
        forrt_rows = list(csv.DictReader(f))
    fields = list(forrt_rows[0].keys())
    removed = {norm(r["orcid"]) for r in csv.DictReader(open(REMOVED, encoding="utf-8"))} if REMOVED.exists() else set()
    forrt_rows = [r for r in forrt_rows if norm(r["orcid"]) not in removed]
    seen = {norm(r["orcid"]) for r in forrt_rows if norm(r["orcid"])} | removed

    added = 0
    with open(extra, newline="", encoding="utf-8") as f:
        extra_rows = list(csv.DictReader(f))
    merged = list(forrt_rows)
    for r in extra_rows:
        oc = norm(r.get("orcid", ""))
        if not oc or oc in seen:
            continue
        seen.add(oc)
        merged.append({k: r.get(k, "") for k in fields})
        added += 1

    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(merged)
    print(f"Merged {len(forrt_rows)} FORRT + {added} extra (of {len(extra_rows)}) "
          f"= {len(merged)} rows -> {out}")


if __name__ == "__main__":
    main()
