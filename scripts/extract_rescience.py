#!/usr/bin/env python3
"""Parse the ReScience C editorial board page into name/orcid/role rows.
Input: data/extra_sources/raw_rescience.html  Output: rescience_people.csv."""
import csv
import html
import re
from pathlib import Path

BASE = Path("data/extra_sources")
SECTIONS = ("Editors-in-Chief", "Associate Editors", "Reviewers")


def main():
    txt = (BASE / "raw_rescience.html").read_text()
    headings = [(m.start(), m.group(2)) for m in
                re.finditer(r'<h2 id="[^"]+">([^<]+)</h2>', txt)] if False else \
               [(m.start(), m.group(1)) for m in re.finditer(r'<h2 id="[^"]+">([^<]+)</h2>', txt)]

    def section_of(pos):
        sec = None
        for start, name in headings:
            if start < pos:
                sec = name
            else:
                break
        return sec

    rows = []
    for m in re.finditer(r"<li>\s*<p>(.*?)</li>", txt, re.S):
        block = m.group(1)
        if section_of(m.start()) not in SECTIONS:
            continue
        a = re.search(r"<a[^>]*>(.*?)</a>", block, re.S)
        if not a:
            continue
        name = html.unescape(re.sub(r"<[^>]+>", "", a.group(1))).strip()
        o = re.search(r"orcid\.org/([0-9X-]{19})", block)
        if name and len(name) < 60:
            rows.append((name, o.group(1) if o else "", section_of(m.start())))

    with (BASE / "rescience_people.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "orcid", "role"])
        w.writerows(rows)
    print(f"Wrote {len(rows)} ReScience people "
          f"({sum(1 for r in rows if r[1])} with ORCID)")


if __name__ == "__main__":
    main()
