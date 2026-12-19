#!/usr/bin/env python3
import csv
import html
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen


FORRT_URL = "https://forrt.org/contributors/"
MIN_EXPECTED_CONTRIBUTORS = 250


def normalize_orcid(value):
    compact = "".join(ch for ch in value.strip().upper() if ch.isdigit() or ch == "X")
    if len(compact) != 16:
        return ""
    formatted = "-".join(compact[i:i + 4] for i in range(0, 16, 4))
    total = 0
    for ch in compact[:-1]:
        if not ch.isdigit():
            return ""
        total = (total + int(ch)) * 2
    remainder = total % 11
    result = (12 - remainder) % 11
    check = "X" if result == 10 else str(result)
    return formatted if compact[-1] == check else ""


def slug_to_name(slug):
    return " ".join(word.capitalize() for word in slug.split("-") if word)


class ContributorParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.current = None
        self.capture_name = False
        self.capture_project = False
        self.current_project = None
        self.current_slug = ""
        self.link_text = ""
        self.in_link = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        if tag == "li" and "contributor-group" in classes:
            self.current = {
                "orcid": attrs.get("id", "").strip(),
                "name": "",
                "projects": [],
                "roles": [],
            }
        elif self.current and tag == "strong":
            self.capture_name = True
        elif self.current and tag == "li" and "contribution" in classes:
            roles = attrs.get("data-roles", "")
            if roles:
                self.current["roles"].extend(r.strip() for r in roles.split(",") if r.strip())
            # Capture the project name. Hyperlinked projects give a clean name in the <a>
            # text; un-linked projects (no dedicated page) are plain text, so fall back to
            # the text before the " as <role>" / " with <role>" markers, then the slug.
            self.current_project = ""
            self.current_slug = attrs.get("data-projects", "").strip()
            self.link_text = ""
            self.in_link = False
            self.capture_project = True
        elif self.current and self.capture_project and tag == "a":
            self.in_link = True
        elif self.current and self.capture_project and tag == "em":
            self.capture_project = False  # first <em> starts the CRediT roles

    def handle_endtag(self, tag):
        if tag == "strong":
            self.capture_name = False
        elif tag == "a":
            self.in_link = False
        elif self.current and tag == "li" and self.current_project is not None:
            self.capture_project = False
            link = " ".join(self.link_text.split()).strip()
            if link:
                project = link
            else:
                plain = " ".join(self.current_project.split()).strip()
                # Drop the role suffix: " with <role…>" or " as <leadership>[ and with …]".
                project = re.sub(r"\s+(?:as|with)\b.*$", "", plain).strip()
            if not project and self.current_slug:
                project = slug_to_name(self.current_slug)
            if project:
                self.current["projects"].append(project)
            self.current_project = None
            self.current_slug = ""
            self.link_text = ""
        elif tag == "li" and self.current is not None and self.current_project is None:
            if self.current["name"]:
                self.rows.append(self.current)
            self.current = None

    def handle_data(self, data):
        if self.current and self.capture_name:
            self.current["name"] += data
        if self.current and self.capture_project:
            self.current_project = (self.current_project or "") + data
            if self.in_link:
                self.link_text += data


def score_forrt(projects, roles):
    text = " ".join(projects + roles).lower()
    score = 0
    reasons = []
    checks = [
        (35, ["fred", "flora", "replication database"], "replication database work"),
        (30, ["reversals", "replications"], "reversals/replications work"),
        (20, ["metascience", "open science", "glossary", "summaries"], "open-science infrastructure"),
        (15, ["project co-lead", "conceptualization", "data-curation", "validation"], "substantive FORRT role"),
    ]
    for points, needles, reason in checks:
        if any(n in text for n in needles):
            score += points
            reasons.append(reason)
    return min(score, 100), "; ".join(dict.fromkeys(reasons))


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("work/forrt_reviewers_seed.csv")
    req = Request(FORRT_URL, headers={"User-Agent": "reviewer-recruitment-prototype/0.1"})
    with urlopen(req, timeout=30) as response:
        page = response.read().decode("utf-8", errors="replace")

    parser = ContributorParser()
    parser.feed(page)
    if len(parser.rows) < MIN_EXPECTED_CONTRIBUTORS:
        raise SystemExit(f"Parsed only {len(parser.rows)} contributors; FORRT markup may have changed.")

    seen = set()
    rows = []
    for row in parser.rows:
        name = html.unescape(" ".join(row["name"].split())).strip()
        orcid = normalize_orcid(row["orcid"])
        if not name or not orcid or orcid in seen:
            continue
        seen.add(orcid)
        projects = sorted(set(row["projects"]))
        roles = sorted(set(row["roles"]))
        score, reason = score_forrt(projects, roles)
        rows.append({
            "name": name,
            "email": "",
            "orcid": orcid,
            "orcid_valid": "true",
            "affiliation": "",
            "forrt_projects": "; ".join(projects),
            "forrt_roles": "; ".join(roles),
            "openalex_id": "",
            "research_topics": "",
            "recent_works": "",
            "fit_notes": reason,
            "replication_open_science_score": score,
            "substantive_fit_score": "",
            "works_total_attributed": "",
            "works_orcid_confirmed": "",
            "central_works_count": "",
            "do_not_contact": "",
            "last_contacted": "",
            "source_url": FORRT_URL,
            "fetched_at": "",
            "exclude_reason": "",
            "contact_source": "",
        })

    rows.sort(key=lambda r: (-int(r["replication_open_science_score"]), r["name"].lower()))
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} contributors to {out}")


if __name__ == "__main__":
    main()
