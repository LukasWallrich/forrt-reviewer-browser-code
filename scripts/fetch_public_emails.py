#!/usr/bin/env python3
"""Find public contact emails for reviewers who have none in the email sheets.

Two sources, both keyed on ORCID:
  1. The public email on the person's ORCID record (self-declared; taken as is).
  2. Author affiliation strings in Europe PMC records that carry the person's
     ORCID. Affiliation strings are shared between co-authors, so an address is
     kept only if its local part contains a token of the person's name; the most
     recent such address wins.

Raw API responses are cached in data/extra_sources/public_email_cache.json, so
reruns only query new ORCIDs. Output uses the Tenzing email schema, with the
source (and publication year for Europe PMC) in source_sheets.

Usage: fetch_public_emails.py <reviewers_csv> <out_csv> <known_emails_csv> [...]
"""
import concurrent.futures as cf
import csv
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from merge_emails import name_tokens, norm_orcid

CACHE = Path("data/extra_sources/public_email_cache.json")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
FIELDS = ["orcid", "first_name", "surname", "full_name", "primary_email", "all_emails", "n_sheets", "source_sheets"]


def get_json(url, accept="application/json"):
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "forrt-reviewer-browser"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch(orcid):
    orcid_emails = [e["email"] for e in get_json(f"https://pub.orcid.org/v3.0/{orcid}/email").get("email", [])]
    query = urllib.parse.quote(f'AUTHORID:"{orcid}"')
    epmc = get_json(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
        f"?query={query}&resultType=core&format=json&pageSize=100"
    )
    affiliations = []
    for rec in epmc.get("resultList", {}).get("result", []):
        for author in rec.get("authorList", {}).get("author", []):
            if author.get("authorId", {}).get("value") != orcid:
                continue
            for aff in author.get("authorAffiliationDetailsList", {}).get("authorAffiliation", []):
                affiliations.append([rec.get("pubYear", ""), aff.get("affiliation", "")])
    return {"orcid_emails": orcid_emails, "affiliations": affiliations}


def clean(email):
    # Affiliation strings often run the address into a following URL or full stop.
    return re.sub(r"(https?|www)$", "", email.lower().rstrip("."))


def pick(raw, toks):
    if raw["orcid_emails"]:
        return raw["orcid_emails"][0].lower(), "ORCID public email"
    best = None
    for year, text in raw["affiliations"]:
        for email in map(clean, EMAIL.findall(text)):
            if any(tok in email.split("@")[0] for tok in toks) and (best is None or year > best[0]):
                best = (year, email)
    return (best[1], f"Europe PMC affiliation {best[0]}") if best else (None, None)


def main():
    reviewers_csv, out_csv, *known_csvs = sys.argv[1:]
    known = set()
    for path in known_csvs:
        known |= {norm_orcid(r["orcid"]) for r in csv.DictReader(open(path, encoding="utf-8")) if r["primary_email"]}
    todo = [r for r in csv.DictReader(open(reviewers_csv, encoding="utf-8")) if r["orcid"] and norm_orcid(r["orcid"]) not in known]

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    missing = [r["orcid"] for r in todo if r["orcid"] not in cache]
    with cf.ThreadPoolExecutor(8) as pool:
        for orcid, raw in zip(missing, pool.map(fetch, missing)):
            cache[orcid] = raw
    CACHE.write_text(json.dumps(cache, indent=1))

    rows = []
    for r in todo:
        parts = r["name"].split()
        email, source = pick(cache[r["orcid"]], name_tokens(r["name"]))
        if email:
            rows.append({
                "orcid": r["orcid"], "first_name": parts[0], "surname": parts[-1], "full_name": r["name"],
                "primary_email": email, "all_emails": f"{email}(1)", "n_sheets": 1, "source_sheets": source,
            })
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} of {len(todo)} reviewers without a sheet email got a public email -> {out_csv}")


if __name__ == "__main__":
    main()
