#!/usr/bin/env python3
"""Extract contributor emails from FORRT Tenzing contributorship Google Sheets.

Driven by the AUTHORITATIVE master list (spreadsheet `tenzing_master_sheet_id`
in config.json, tab "TENZING SHEETS SOURCE").
That tab lists ~73 Tenzing sheets, each as a link that includes a specific tab
(gid). For each row we parse the spreadsheetId and gid from the link, resolve
the gid to a tab title, read that tab, locate contributor columns by header name
(positions vary between sheets), normalise ORCID iDs and emails, and aggregate
into per-person records keyed by ORCID (when present) else normalised full name.

Output: data/tenzing_emails.csv (gitignored; contains personal emails).

Reproducible: raw sheet JSON is cached under CACHE_DIR so re-runs don't re-hit
the API. On HTTP 429 / RESOURCE_EXHAUSTED we sleep ~60s and retry. Delete the
cache dir to force a fresh fetch.
"""
import csv
import json
import os
import re
import subprocess
import sys
import time

GWS = "/opt/homebrew/bin/gws"
from project_config import CONFIG, ROOT

MASTER_ID = CONFIG["tenzing_master_sheet_id"]
MASTER_TAB = "TENZING SHEETS SOURCE"
REPO = str(ROOT)
CACHE_DIR = os.environ.get("TENZING_CACHE", os.path.join(REPO, "data", "cache", "tenzing_raw"))
OUT_CSV = os.path.join(REPO, "data", "tenzing_emails.csv")

ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")
SID_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)")
GID_RE = re.compile(r"[?#&]gid=(\d+)")


def gws(args, params, retries=3):
    """Run a gws command; retry on 429/RESOURCE_EXHAUSTED after a ~60s sleep.

    Returns parsed JSON, or raises RuntimeError for a genuine (e.g. 403/404)
    failure.
    """
    cmd = [GWS] + args + ["--params", json.dumps(params), "--format", "json"]
    last = ""
    for attempt in range(retries + 1):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            return json.loads(res.stdout)
        last = (res.stderr or "") + (res.stdout or "")
        low = last.lower()
        if ("429" in low or "resource_exhausted" in low or "quota" in low
                or "rate limit" in low) and attempt < retries:
            print(f"  quota hit; sleeping 60s (attempt {attempt + 1})",
                  file=sys.stderr)
            time.sleep(60)
            continue
        raise RuntimeError(f"gws failed: {' '.join(args)}\n{last}")
    raise RuntimeError(f"gws failed after retries: {' '.join(args)}\n{last}")


def read_master():
    d = gws(
        ["sheets", "spreadsheets", "values", "get"],
        {"spreadsheetId": MASTER_ID, "range": f"{MASTER_TAB}!A2:C980"},
    )
    rows = []
    for r in d.get("values", []):
        name = (r[0] if len(r) > 0 else "").strip()
        link = (r[2] if len(r) > 2 else "").strip()
        if not link:
            continue
        m = SID_RE.search(link)
        if not m:
            continue
        sid = m.group(1)
        g = GID_RE.search(link)
        gid = int(g.group(1)) if g else 0
        rows.append({"name": name or sid, "sid": sid, "gid": gid, "link": link})
    return rows


def fetch_sheet(sid, gid):
    """Return {'title':..., 'values':[[...]]} for the tab matching gid, cached.

    Resolves gid -> tab title via a metadata call; if no sheet matches the gid
    (or gid missing), uses the sheet at index 0 / first returned.
    """
    cache = os.path.join(CACHE_DIR, f"{sid}__{gid}.json")
    if os.path.exists(cache):
        with open(cache) as fh:
            return json.load(fh)
    meta = gws(
        ["sheets", "spreadsheets", "get"],
        {"spreadsheetId": sid,
         "fields": "sheets(properties(title,sheetId,index))"},
    )
    props = [s["properties"] for s in meta.get("sheets", [])]
    if not props:
        raise RuntimeError("no sheets in spreadsheet")
    match = next((p for p in props if p.get("sheetId") == gid), None)
    if match is None:
        props_sorted = sorted(props, key=lambda p: p.get("index", 0))
        match = props_sorted[0]
    title = match["title"]
    time.sleep(1.0)  # pace calls to reduce 429s
    vals = gws(
        ["sheets", "spreadsheets", "values", "get"],
        {"spreadsheetId": sid, "range": title},
    )
    data = {"title": title, "gid": match.get("sheetId"),
            "values": vals.get("values", [])}
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(cache, "w") as fh:
        json.dump(data, fh)
    return data


def norm_cell(x):
    return (x or "").strip()


def norm_orcid(x):
    s = re.sub(r"\s+", "", (x or "")).upper()
    s = s.replace("HTTPS://ORCID.ORG/", "").replace("HTTP://ORCID.ORG/", "")
    s = s.replace("ORCID.ORG/", "")
    return s if ORCID_RE.match(s) else ""


def norm_email(x):
    s = (x or "").strip().lower()
    if "@" not in s:
        return ""
    local, _, domain = s.partition("@")
    if not local or "." not in domain:
        return ""
    if " " in s:
        return ""
    return s


def find_header(values):
    """Return (row_index, colmap) or (None, None)."""
    for i, row in enumerate(values):
        low = [norm_cell(c).lower() for c in row]
        has_email = any("email address" in c for c in low)
        has_orcid = any("orcid" in c for c in low)
        if has_email and has_orcid:
            colmap = {}
            for j, c in enumerate(low):
                if c in ("first name", "firstname") and "first" not in colmap:
                    colmap["first"] = j
                elif c in ("middle name", "middlename") and "middle" not in colmap:
                    colmap["middle"] = j
                elif c in ("surname", "last name", "lastname") and "surname" not in colmap:
                    colmap["surname"] = j
                elif "orcid" in c and "orcid" not in colmap:
                    colmap["orcid"] = j
                elif "email address" in c and "email" not in colmap:
                    colmap["email"] = j
                elif ("affiliation" in c) and "affil" not in colmap:
                    colmap["affil"] = j
            return i, colmap
    return None, None


def cell(row, idx):
    if idx is None or idx >= len(row):
        return ""
    return norm_cell(row[idx])


def collapse_ws(s):
    return re.sub(r"\s+", " ", s).strip()


def main():
    links = read_master()
    print(f"Master list: {len(links)} linked sheets", file=sys.stderr)

    people = {}  # key -> record
    processed = 0
    skipped = []

    for f in links:
        sid, gid, name = f["sid"], f["gid"], f["name"]
        try:
            data = fetch_sheet(sid, gid)
        except Exception as e:
            msg = str(e)
            low = msg.lower()
            if "403" in low or "permission" in low or "404" in low or "not found" in low:
                reason = f"permission/not-found: {msg.splitlines()[-1][:120]}"
            else:
                reason = f"fetch error: {msg.splitlines()[-1][:120]}"
            skipped.append((name, reason))
            print(f"  SKIP {name}: {reason}", file=sys.stderr)
            continue
        values = data.get("values", [])
        hrow, colmap = find_header(values)
        if hrow is None:
            skipped.append((name, "no header row with Email address + ORCID"))
            print(f"  SKIP {name}: no header", file=sys.stderr)
            continue
        processed += 1
        for row in values[hrow + 1:]:
            first = cell(row, colmap.get("first"))
            middle = cell(row, colmap.get("middle"))
            surname = cell(row, colmap.get("surname"))
            orcid = norm_orcid(cell(row, colmap.get("orcid")))
            email = norm_email(cell(row, colmap.get("email")))
            full_name = collapse_ws(" ".join(x for x in [first, middle, surname] if x))
            if not email and not orcid:
                continue
            key = orcid if orcid else full_name.lower()
            if not key:
                continue
            rec = people.setdefault(
                key,
                {
                    "orcid": orcid,
                    "first_name": first,
                    "surname": surname,
                    "full_name": full_name,
                    "emails": {},  # email -> set of sheet names
                    "sheets": set(),
                },
            )
            if not rec["orcid"] and orcid:
                rec["orcid"] = orcid
            if not rec["first_name"] and first:
                rec["first_name"] = first
            if not rec["surname"] and surname:
                rec["surname"] = surname
            if not rec["full_name"] and full_name:
                rec["full_name"] = full_name
            rec["sheets"].add(name)
            if email:
                rec["emails"].setdefault(email, set()).add(name)

    # Keep only people with at least one email
    people = {k: v for k, v in people.items() if v["emails"]}

    def pick_primary(emails):
        ranked = sorted(emails.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        return ranked[0][0]

    rows = []
    for rec in people.values():
        emails = rec["emails"]
        primary = pick_primary(emails)
        all_emails = "; ".join(
            f"{e}({len(s)})"
            for e, s in sorted(emails.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        )
        srcs = sorted(rec["sheets"])
        if len(srcs) > 6:
            src_str = "; ".join(srcs[:6]) + f"; +{len(srcs) - 6} more"
        else:
            src_str = "; ".join(srcs)
        rows.append(
            {
                "orcid": rec["orcid"],
                "first_name": rec["first_name"],
                "surname": rec["surname"],
                "full_name": rec["full_name"],
                "primary_email": primary,
                "all_emails": all_emails,
                "n_sheets": len(rec["sheets"]),
                "source_sheets": src_str,
            }
        )

    rows.sort(key=lambda r: (r["surname"].lower(), r["full_name"].lower()))

    os.makedirs(os.path.dirname(OUT_CSV), exist_ok=True)
    cols = [
        "orcid",
        "first_name",
        "surname",
        "full_name",
        "primary_email",
        "all_emails",
        "n_sheets",
        "source_sheets",
    ]
    with open(OUT_CSV, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)

    # ---- validation report to stdout ----
    with_orcid = sum(1 for r in rows if r["orcid"])
    multi = [rec for rec in people.values() if len(rec["emails"]) > 1]
    report = {
        "links_total": len(links),
        "processed": processed,
        "skipped": skipped,
        "distinct_people_with_email": len(rows),
        "with_orcid": with_orcid,
        "name_only": len(rows) - with_orcid,
        "multi_email_count": len(multi),
        "multi_examples": [
            {
                "name": rec["full_name"] or "(no name)",
                "emails": sorted(rec["emails"].keys()),
            }
            for rec in sorted(multi, key=lambda r: -len(r["emails"]))[:10]
        ],
        "out_csv": OUT_CSV,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
