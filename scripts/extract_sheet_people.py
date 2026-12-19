#!/usr/bin/env python3
"""Extract candidate people (name/email/area/source) from the R2 recruitment
Google Sheet tabs. Each tab has a different header layout, so the column map is
specified per tab. Output: data/extra_sources/sheet_people.csv."""
import csv
import json
import re
from pathlib import Path

BASE = Path("data/extra_sources")

# tab file -> (source label, header_row_index, name_col, email_col, area_cols)
TABS = {
    "raw_sheet_Editorial_Board.json":     ("R2 Editorial Board",   0, 0, 2, [1, 3, 4]),
    "raw_sheet_Advisory_Board.json":      ("R2 Advisory Board",    3, 0, 2, [1]),
    "raw_sheet_R2_Associates.json":       ("R2 Associate sign-up", 0, 5, 6, [3, 2, 7]),
    "raw_sheet_Potential_Reviewers.json": ("R2 Potential Reviewer",0, 0, 1, [2]),
}

def clean(s):
    return " ".join((s or "").replace("\r", " ").replace("​", "").split()).strip()


def fix_name(name):
    name = re.sub(r"\[[^\]]*\]", "", name).strip()          # drop [Nickname]
    name = name.rstrip("?").strip()
    name = re.sub(r",\s*(?:Jr|Sr|II|III|IV)\.?$", "", name, flags=re.I).strip()  # drop generational suffix
    # "Surname, Initials (Firstname)" or "Surname, Firstname" -> "Firstname Surname"
    m = re.match(r"^([A-Za-zÀ-ÿ'’-]+),\s*(.+)$", name)
    if m:
        surname, rest = m.group(1), m.group(2)
        paren = re.search(r"\(([^)]+)\)", rest)
        first = paren.group(1).strip() if paren else re.sub(r"\([^)]*\)", "", rest).strip()
        first = re.sub(r"\b[A-Z]\.?\b", "", first).strip() or first  # drop bare initials
        if first:
            name = f"{first} {surname}"
    name = re.sub(r"\([^)]*\)", "", name).strip()            # drop trailing (Institution)
    return " ".join(name.split())


def looks_like_person(name):
    if not name:
        return False
    if any(ch in name for ch in ":@/") or "@" in name or any(c.isdigit() for c in name):
        return False
    if name.startswith("-") or name.endswith(","):
        return False
    words = name.split()
    if not (1 < len(words) <= 5):
        return False
    # every word must start with an uppercase letter (allow lowercase particles)
    particles = {"van", "de", "der", "den", "von", "di", "la", "le", "del", "dos", "da"}
    for w in words:
        if w.lower() in particles:
            continue
        if not w[0].isupper():
            return False
    return True


def first_email(cell):
    cell = clean(cell)
    if not cell:
        return ""
    for tok in re.split(r"[;, ]+", cell):
        if "@" in tok:
            return tok.strip().strip(".")
    return ""


def main():
    out = []
    seen = set()
    for fn, (source, hdr, ncol, ecol, acols) in TABS.items():
        data = json.loads((BASE / fn).read_text())
        rows = data.get("values", [])
        for r in rows[hdr + 1:]:
            raw = clean(r[ncol]) if len(r) > ncol else ""
            if not raw:
                break  # member table ends at first blank name row (drops agenda/notes below)
            name = fix_name(raw)
            if not looks_like_person(name):
                continue
            email = first_email(r[ecol]) if len(r) > ecol else ""
            areas = "; ".join(clean(r[c]) for c in acols if len(r) > c and clean(r[c]))
            key = name.lower()
            if key in seen:
                # merge sources / fill email
                for o in out:
                    if o["name"].lower() == key:
                        if source not in o["source"]:
                            o["source"] += "; " + source
                        if not o["email"] and email:
                            o["email"] = email
                        if areas and areas not in o["area"]:
                            o["area"] = (o["area"] + " | " + areas).strip(" |")
                        break
                continue
            seen.add(key)
            out.append({"name": name, "email": email, "area": areas[:300], "source": source})

    outfile = BASE / "sheet_people.csv"
    with outfile.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "email", "area", "source"])
        w.writeheader()
        w.writerows(out)
    print(f"Wrote {len(out)} unique sheet people to {outfile}")
    from collections import Counter
    c = Counter(s for o in out for s in o["source"].split("; "))
    for k, v in c.most_common():
        print(f"  {v:4d}  {k}")


if __name__ == "__main__":
    main()
