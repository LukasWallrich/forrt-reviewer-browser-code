#!/usr/bin/env python3
"""Merge the three extra-source people lists (ReScience board, R2 Google Sheet
tabs, large-scale replication project authors), resolve missing ORCIDs against
OpenAlex conservatively (accept only a confident match, else drop), and emit:

  data/extra_sources_seed.csv   - new people in seed.csv schema (valid ORCID only,
                                  de-duplicated against the existing FORRT seed)
  data/extra_sources/missing_orcid.csv - people we could not confidently resolve,
                                  for later manual augmentation.

Network lookups are cached in data/extra_sources/orcid_cache.json so re-runs are
cheap and deterministic.
"""
import csv
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

OPENALEX_KEY = os.environ.get("OPENALEX_API_KEY", "")

BASE = Path("data/extra_sources")
CACHE_PATH = BASE / "orcid_cache.json"
SEED_PATH = Path("data/seed.csv")
OUT_SEED = Path("data/extra_sources_seed.csv")
OUT_MISSING = BASE / "missing_orcid.csv"
OPENALEX = "https://api.openalex.org"
from project_config import CONFIG

MAILTO = CONFIG["contact_email"]
UA = f"forrt-reviewer/0.1 (mailto:{MAILTO})"

STOP = set("the a an of for and to in on at open science research psychology "
           "studies study department university institute center centre school "
           "college faculty methods method data reproducibility replication "
           "replicability sciences social human general various".split())


# ---------- ORCID checksum (same logic as build_forrt_seed) ----------
def normalize_orcid(value):
    compact = "".join(ch for ch in (value or "").strip().upper() if ch.isdigit() or ch == "X")
    if len(compact) != 16:
        return ""
    formatted = "-".join(compact[i:i + 4] for i in range(0, 16, 4))
    total = 0
    for ch in compact[:-1]:
        if not ch.isdigit():
            return ""
        total = (total + int(ch)) * 2
    check = "X" if (12 - total % 11) % 11 == 10 else str((12 - total % 11) % 11)
    return formatted if compact[-1] == check else ""


# ---------- name helpers ----------
def strip_accents(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def norm_name(name):
    n = strip_accents(name).lower()
    n = re.sub(r"[^a-z\s-]", " ", n)
    toks = [t for t in re.split(r"[\s-]+", n) if t and len(t) > 1]  # drop initials
    return toks


def name_key(name):
    toks = norm_name(name)
    if not toks:
        return ""
    return toks[0] + "|" + toks[-1]  # first + last


def context_tokens(text):
    toks = set(re.split(r"[^a-z]+", strip_accents(text or "").lower()))
    return {t for t in toks if len(t) > 3 and t not in STOP}


# ---------- OpenAlex ----------
_cache = {}


def load_cache():
    global _cache
    if CACHE_PATH.exists():
        _cache = json.loads(CACHE_PATH.read_text())


def save_cache():
    CACHE_PATH.write_text(json.dumps(_cache, ensure_ascii=False, indent=0))


def _fetch(name):
    params = {"search": name, "per-page": 25}
    if OPENALEX_KEY:
        params["api_key"] = OPENALEX_KEY
    else:
        params["mailto"] = MAILTO
    url = f"{OPENALEX}/authors?" + urlencode(params)
    req = Request(url, headers={"User-Agent": UA})
    with urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def openalex_authors(name):
    if name in _cache:
        return _cache[name]
    delay = 1.0
    for attempt in range(6):
        try:
            data = _fetch(name)
            out = []
            for a in data.get("results", []):
                insts = a.get("last_known_institutions") or []
                out.append({
                    "display_name": a.get("display_name", ""),
                    "orcid": a.get("orcid") or "",
                    "works_count": a.get("works_count", 0),
                    "inst": "; ".join(i.get("display_name", "") for i in insts),
                    "topics": "; ".join(t.get("display_name", "") for t in (a.get("topics") or [])[:6]),
                })
            _cache[name] = out  # cache only on success
            time.sleep(0.15)
            return out
        except HTTPError as e:
            if e.code == 429 and attempt < 5:
                time.sleep(delay)
                delay *= 2
                continue
            print(f"    lookup error for {name!r}: {e}", file=sys.stderr)
            return None  # do NOT cache failure
        except Exception as e:
            print(f"    lookup error for {name!r}: {e}", file=sys.stderr)
            return None


def resolve(name, context):
    """Return (orcid, note). orcid='' if not confidently resolved."""
    want = name_key(name)
    if not want:
        return "", "unparseable-name"
    cands = openalex_authors(name)
    if cands is None:
        return "", "lookup-failed"
    matches = []
    for c in cands:
        oc = normalize_orcid(c["orcid"])
        if not oc:
            continue
        if name_key(c["display_name"]) == want:
            matches.append((oc, c))
    if not matches:
        return "", "no-orcid-match"
    distinct = {oc for oc, _ in matches}
    if len(distinct) == 1:
        return matches[0][0], "single-match"
    # multiple distinct ORCIDs for the same name -> disambiguate by context
    ctx = context_tokens(context)
    if not ctx:
        return "", f"ambiguous({len(distinct)})-no-context"
    scored = []
    for oc, c in matches:
        cand_txt = context_tokens(c["inst"] + " " + c["topics"])
        scored.append((len(ctx & cand_txt), c["works_count"], oc))
    scored.sort(reverse=True)
    top, second = scored[0], scored[1]
    if top[0] >= 2 and top[0] > second[0]:
        return top[2], f"context-disambiguated({top[0]}v{second[0]})"
    return "", f"ambiguous({len(distinct)})-unresolved"


# ---------- load sources into unified candidates ----------
def load_candidates():
    cands = []  # dict: name, orcid, sources[list], context

    def add(name, orcid, source, context, email=""):
        cands.append({"name": name.strip(), "orcid": normalize_orcid(orcid),
                      "raw_orcid": orcid, "sources": [source], "context": context,
                      "email": (email or "").strip().lower()})

    for r in csv.DictReader((BASE / "rescience_people.csv").open()):
        add(r["name"], r["orcid"], f"ReScience C ({r['role']})", "computational reproducibility; " + r["role"])
    for r in csv.DictReader((BASE / "sheet_people.csv").open()):
        add(r["name"], "", r["source"], r["area"], email=r.get("email", ""))
    for r in csv.DictReader((BASE / "project_authors.csv").open()):
        if not r["name"]:
            continue
        add(r["name"], r["orcid"], f"Replication project author: {r['project']}",
            r["project"] + "; " + r["resolved_title"])
    return cands


def merge(cands):
    """Merge by ORCID when known, else by normalized name key."""
    by_orcid = {}
    by_name = {}
    merged = []

    def combine(dst, src):
        for s in src["sources"]:
            if s not in dst["sources"]:
                dst["sources"].append(s)
        if len(src["context"]) > len(dst["context"]):
            dst["context"] = src["context"]
        if not dst["orcid"] and src["orcid"]:
            dst["orcid"] = src["orcid"]
        if not dst.get("email") and src.get("email"):
            dst["email"] = src["email"]

    for c in cands:
        if c["orcid"] and c["orcid"] in by_orcid:
            combine(by_orcid[c["orcid"]], c)
            continue
        nk = name_key(c["name"])
        if not c["orcid"] and nk and nk in by_name:
            combine(by_name[nk], c)
            continue
        merged.append(c)
        if c["orcid"]:
            by_orcid[c["orcid"]] = c
        if nk:
            by_name.setdefault(nk, c)
    return merged


SEED_FIELDS = ["name", "email", "orcid", "orcid_valid", "affiliation", "forrt_projects",
               "forrt_roles", "openalex_id", "research_topics", "recent_works", "fit_notes",
               "replication_open_science_score", "substantive_fit_score", "works_total_attributed",
               "works_orcid_confirmed", "central_works_count", "do_not_contact", "last_contacted",
               "source_url", "fetched_at", "exclude_reason", "contact_source"]


def main():
    load_cache()
    cands = merge(load_candidates())
    print(f"{len(cands)} unique candidates after merge")

    # existing FORRT seed ORCIDs (avoid duplicates) + names (flag likely-known people)
    existing = set()
    existing_names = {}
    if SEED_PATH.exists():
        for r in csv.DictReader(SEED_PATH.open()):
            oc = normalize_orcid(r.get("orcid", ""))
            if oc:
                existing.add(oc)
            nk = name_key(r.get("name", ""))
            if nk:
                existing_names[nk] = r.get("name", "")

    seed_rows, missing_rows, email_rows = [], [], []
    n_resolved = n_provided = n_dupe = 0
    for i, c in enumerate(cands, 1):
        orcid = c["orcid"]
        note = "provided" if orcid else ""
        if not orcid:
            orcid, note = resolve(c["name"], c["context"])
            if orcid:
                n_resolved += 1
        else:
            n_provided += 1
        if i % 40 == 0:
            save_cache()
            print(f"  {i}/{len(cands)} processed")

        source_label = "; ".join(c["sources"])
        if not orcid:
            already = existing_names.get(name_key(c["name"]), "")
            missing_rows.append({"name": c["name"], "sources": source_label,
                                 "context": c["context"][:200], "reason": note,
                                 "maybe_already_in_forrt_as": already})
            continue
        if orcid in existing:
            n_dupe += 1
            continue
        existing.add(orcid)  # also de-dupe within this batch
        if c.get("email") and "@" in c["email"]:
            toks = c["name"].split()
            email_rows.append({
                "orcid": orcid,
                "first_name": toks[0] if toks else "",
                "surname": toks[-1] if len(toks) > 1 else "",
                "full_name": c["name"],
                "primary_email": c["email"],
                "all_emails": f"{c['email']}(1)",
                "n_sheets": 1,
                "source_sheets": "; ".join(c["sources"])[:120],
            })
        seed_rows.append({
            **{k: "" for k in SEED_FIELDS},
            "name": c["name"],
            "orcid": orcid,
            "orcid_valid": "true",
            "forrt_projects": source_label,
            "fit_notes": f"Added from external source ({note}). Context: {c['context'][:180]}",
            "replication_open_science_score": 0,
            "source_url": "external-source",
        })
    save_cache()

    OUT_SEED.parent.mkdir(parents=True, exist_ok=True)
    with OUT_SEED.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SEED_FIELDS)
        w.writeheader()
        w.writerows(seed_rows)
    with OUT_MISSING.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "sources", "context", "reason",
                                          "maybe_already_in_forrt_as"])
        w.writeheader()
        w.writerows(missing_rows)
    email_out = BASE / "extra_emails.csv"
    with email_out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["orcid", "first_name", "surname", "full_name",
                                          "primary_email", "all_emails", "n_sheets", "source_sheets"])
        w.writeheader()
        w.writerows(email_rows)

    print(f"\nProvided ORCID: {n_provided} | resolved via OpenAlex: {n_resolved} | "
          f"already in FORRT seed: {n_dupe}")
    print(f"NEW seed rows: {len(seed_rows)} -> {OUT_SEED}")
    print(f"Emails carried from sources: {len(email_rows)} -> {email_out}")
    print(f"Missing/unresolved: {len(missing_rows)} -> {OUT_MISSING}")
    from collections import Counter
    print("Missing reasons:", dict(Counter(r["reason"] for r in missing_rows)))


if __name__ == "__main__":
    main()
