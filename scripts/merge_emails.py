#!/usr/bin/env python3
"""Merge Tenzing-sourced contributor emails into the reviewer CSV.

Matches emails to reviewers by ORCID (primary) and by exact normalised full
name (fallback, only when the name is unique on both sides). When a person has
several candidate emails, the primary is chosen by name affinity first (an email
whose local-part contains the person's first name or surname), then by how many
sheets it appeared in. This automatically discards stray wrong-person addresses
(e.g. a colleague's email mistakenly typed into another row).

Usage: merge_emails.py <reviewers_csv> <emails_csv> <output_csv>
"""
import csv
import re
import sys


def norm_orcid(value):
    return (value or "").strip().upper().replace("HTTPS://ORCID.ORG/", "")


def norm_name(value):
    return " ".join((value or "").lower().split())


def name_tokens(*parts):
    toks = set()
    for part in parts:
        for tok in re.split(r"[^a-z]+", (part or "").lower()):
            if len(tok) >= 3:
                toks.add(tok)
    return toks


def parse_all_emails(value):
    """'a@x(2); b@y(1)' -> [(email, count), ...]."""
    out = []
    for chunk in (value or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = re.match(r"^(.*?)(?:\((\d+)\))?$", chunk)
        email = m.group(1).strip().lower()
        count = int(m.group(2)) if m.group(2) else 1
        if "@" in email and "." in email.split("@")[-1]:
            out.append((email, count))
    return out


def choose_email(record):
    candidates = parse_all_emails(record.get("all_emails")) or (
        [(record["primary_email"].strip().lower(), 1)] if record.get("primary_email") else []
    )
    if not candidates:
        return ""
    toks = name_tokens(record.get("first_name"), record.get("surname"), record.get("full_name"))

    def score(item):
        email, count = item
        local = email.split("@")[0]
        affinity = 1 if any(tok in local for tok in toks) else 0
        return (affinity, count)

    return max(candidates, key=score)[0]


def main():
    reviewers_csv, emails_csv, out_csv = sys.argv[1:4]
    reviewers = list(csv.DictReader(open(reviewers_csv, newline="", encoding="utf-8")))
    emails = list(csv.DictReader(open(emails_csv, newline="", encoding="utf-8")))

    by_orcid = {norm_orcid(e["orcid"]): e for e in emails if e["orcid"]}

    # Name index: only names that are unique among email-people AND unique among reviewers.
    from collections import Counter
    email_name_counts = Counter(norm_name(e["full_name"]) for e in emails)
    rev_name_counts = Counter(norm_name(r["name"]) for r in reviewers)
    by_name = {
        norm_name(e["full_name"]): e
        for e in emails
        if email_name_counts[norm_name(e["full_name"])] == 1
    }

    fieldnames = list(reviewers[0].keys())
    for col in ("email", "email_source"):
        if col not in fieldnames:
            fieldnames.append(col)

    n_orcid = n_name = 0
    for r in reviewers:
        rec = by_orcid.get(norm_orcid(r["orcid"]))
        source = "orcid"
        if not rec:
            nm = norm_name(r["name"])
            if rev_name_counts[nm] == 1 and nm in by_name:
                rec = by_name[nm]
                source = "name"
        if rec:
            email = choose_email(rec)
            if email:
                r["email"] = email
                r["email_source"] = source
                if source == "orcid":
                    n_orcid += 1
                else:
                    n_name += 1
                continue
        r["email"] = ""
        r["email_source"] = ""

    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(reviewers)

    total = n_orcid + n_name
    print(f"Merged emails into {out_csv}")
    print(f"  {total}/{len(reviewers)} reviewers now have an email "
          f"({n_orcid} by ORCID, {n_name} by unique name)")


if __name__ == "__main__":
    main()
