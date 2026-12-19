#!/usr/bin/env python3
"""Resolve each large-scale replication project to an OpenAlex work (by DOI, or
title search) and extract the first-5 authors, the last author, and any
corresponding authors, with their ORCIDs. Prints the resolved title for manual
verification. Output: data/extra_sources/project_authors.csv."""
import csv
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

OPENALEX = "https://api.openalex.org"
from project_config import CONFIG

MAILTO = CONFIG["contact_email"]
BASE = Path("data/extra_sources")


def fetch(url):
    req = Request(url, headers={"User-Agent": f"forrt-reviewer/0.1 (mailto:{MAILTO})"})
    with urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def resolve_work(entry):
    doi = (entry.get("doi") or "").strip()
    if doi:
        try:
            return fetch(f"{OPENALEX}/works/doi:{quote(doi)}")
        except Exception as e:
            print(f"    DOI lookup failed ({doi}): {e}", file=sys.stderr)
    if entry.get("search"):
        params = urlencode({"search": entry["search"], "per-page": 3})
        try:
            res = fetch(f"{OPENALEX}/works?{params}").get("results", [])
            return res[0] if res else None
        except Exception as e:
            print(f"    search failed: {e}", file=sys.stderr)
    return None


def canon_orcid(v):
    return (v or "").upper().replace("HTTPS://ORCID.ORG/", "").replace("HTTP://ORCID.ORG/", "")


def pick_authors(work):
    """first 5 + last + any corresponding; dedup preserving reason."""
    aus = work.get("authorships", [])
    n = len(aus)
    picks = {}  # idx -> reason set
    for i in range(min(5, n)):
        picks.setdefault(i, set()).add("first5")
    if n:
        picks.setdefault(n - 1, set()).add("last")
    for i, a in enumerate(aus):
        if a.get("is_corresponding"):
            picks.setdefault(i, set()).add("corresponding")
    out = []
    for i in sorted(picks):
        a = aus[i]
        au = a.get("author") or {}
        out.append({
            "name": au.get("display_name", ""),
            "orcid": canon_orcid(au.get("orcid") or ""),
            "position": a.get("author_position", ""),
            "reason": "+".join(sorted(picks[i])),
        })
    return out, n


def main():
    cfg = json.loads((BASE / "project_dois.json").read_text())
    rows = []
    for entry in cfg["projects"]:
        pname = entry["name"]
        if entry.get("manual") and not entry.get("doi"):
            print(f"[MANUAL] {pname}: {entry['manual']}")
            for nm in entry["manual"]:
                rows.append({"name": nm, "orcid": "", "project": pname,
                             "reason": "manual", "resolved_title": "(no single paper)"})
            continue
        work = resolve_work(entry)
        time.sleep(0.1)
        if not work:
            print(f"[MISS] {pname}: could not resolve")
            rows.append({"name": "", "orcid": "", "project": pname,
                         "reason": "unresolved", "resolved_title": ""})
            continue
        title = work.get("display_name", "")
        picks, n = pick_authors(work)
        print(f"[OK] {pname}\n     -> {title[:90]} ({n} authors, {len(picks)} picked)")
        for p in picks:
            rows.append({"name": p["name"], "orcid": p["orcid"], "project": pname,
                         "reason": p["reason"], "resolved_title": title})

    outfile = BASE / "project_authors.csv"
    with outfile.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "orcid", "project", "reason", "resolved_title"])
        w.writeheader()
        w.writerows(rows)
    named = [r for r in rows if r["name"]]
    print(f"\nWrote {len(rows)} rows ({len(named)} named, "
          f"{sum(1 for r in named if r['orcid'])} with ORCID) to {outfile}")


if __name__ == "__main__":
    main()
