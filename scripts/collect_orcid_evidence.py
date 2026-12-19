#!/usr/bin/env python3
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


OPENALEX = "https://api.openalex.org"
ORCID = "https://pub.orcid.org/v3.0"
from project_config import CONFIG

MAILTO = CONFIG["contact_email"]
# All OpenAlex keys, tried in order: when one key's daily budget runs out, the
# next one takes over. Without a key a full run gets 429-throttled.
OPENALEX_KEYS = [k for k in os.environ.get("OPENALEX_API_KEYS", os.environ.get("OPENALEX_API_KEY", "")).split(",") if k]


class BudgetExhausted(Exception):
    """Every OpenAlex key is out of daily budget. Deliberately not an HTTPError,
    so callers cannot record it as 'no works'."""


def _with_key(url):
    if OPENALEX_KEYS and url.startswith(OPENALEX):
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}api_key={OPENALEX_KEYS[0]}"
    return url


def fetch_json(url, accept="application/json", retries=5):
    """Fetch JSON with retry/backoff on 429 and 5xx. An exhausted key budget
    switches to the next key; BudgetExhausted is raised when none are left."""
    delay = 1.0
    attempt = 0
    while True:
        req = Request(
            _with_key(url),
            headers={
                "Accept": accept,
                "User-Agent": f"forrt-reviewer-recruitment/0.1 (mailto:{MAILTO})",
            },
        )
        try:
            with urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as e:
            if e.code == 429 and b"Insufficient budget" in e.read():
                OPENALEX_KEYS.pop(0)
                if not OPENALEX_KEYS:
                    raise BudgetExhausted("all OpenAlex keys are out of daily budget") from e
                print(f"  OpenAlex key budget exhausted; {len(OPENALEX_KEYS)} key(s) left", file=sys.stderr)
                continue
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                attempt += 1
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            raise


def inverted_abstract(index):
    if not index:
        return ""
    positions = []
    for word, nums in index.items():
        for num in nums:
            positions.append((num, word))
    return " ".join(word for _, word in sorted(positions))


def canonical_orcid(value):
    return value.strip().upper().replace("HTTPS://ORCID.ORG/", "")


def compact_orcid_record(orcid):
    if not orcid:
        return {"keywords": "", "employments": "", "websites": ""}
    try:
        record = fetch_json(f"{ORCID}/{orcid}/record")
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
        return {"keywords": "", "employments": "", "websites": ""}

    keywords = []
    for item in (((record.get("person") or {}).get("keywords") or {}).get("keyword") or []):
        content = item.get("content")
        if content:
            keywords.append(content)

    employments = []
    groups = (((record.get("activities-summary") or {}).get("employments") or {}).get("affiliation-group") or [])
    for group in groups[:5]:
        summaries = group.get("summaries") or []
        if not summaries:
            continue
        summary = (summaries[0].get("employment-summary") or {})
        org = (summary.get("organization") or {}).get("name")
        role = summary.get("role-title")
        if org and role:
            employments.append(f"{role}, {org}")
        elif org:
            employments.append(org)

    websites = []
    for item in (((record.get("person") or {}).get("researcher-urls") or {}).get("researcher-url") or []):
        url = ((item.get("url") or {}).get("value") or "").strip()
        if url:
            websites.append(url)

    return {
        "keywords": "; ".join(dict.fromkeys(keywords)),
        "employments": "; ".join(dict.fromkeys(employments)),
        "websites": "; ".join(dict.fromkeys(websites)),
    }


def author_by_orcid(orcid):
    if not orcid:
        return None
    try:
        data = fetch_json(f"{OPENALEX}/authors/orcid:{orcid}")
        return data if data.get("id") else None
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as e:
        print(f"  WARN author_by_orcid({orcid}) failed after retries: {e}", file=sys.stderr)
        return None


def works_for_orcid(orcid, max_works=1000):
    """Newest-first works carrying the ORCID, paged 200 at a time up to
    max_works (prolific authors have hundreds of recent OSF/Zenodo records)."""
    works, cursor = [], "*"
    while cursor and len(works) < max_works:
        params = urlencode(
            {
                "filter": f"author.orcid:{canonical_orcid(orcid)},type:!dataset,type:!peer-review",
                "sort": "publication_year:desc",
                "per-page": 200,
                "cursor": cursor,
            }
        )
        try:
            page = fetch_json(f"{OPENALEX}/works?{params}")
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as e:
            print(f"  WARN works_for_orcid({orcid}) failed after {len(works)} works: {e}", file=sys.stderr)
            break
        works.extend(page.get("results", []))
        cursor = (page.get("meta") or {}).get("next_cursor") if page.get("results") else None
    return works[:max_works]


def author_position(work, orcid):
    orcids = [
        canonical_orcid((a.get("author") or {}).get("orcid") or "")
        for a in work.get("authorships", [])
    ]
    target = canonical_orcid(orcid)
    for i, author_orcid in enumerate(orcids):
        if author_orcid == target:
            if i == 0:
                return "first"
            if i == len(orcids) - 1:
                return "last"
            return "middle"
    return ""


def authorship_for_target(work, orcid):
    target = canonical_orcid(orcid)
    for authorship in work.get("authorships", []):
        author = authorship.get("author") or {}
        if canonical_orcid(author.get("orcid") or "") == target:
            return authorship
    return None


def deduplicate_works(works):
    best = {}
    for i, work in enumerate(works):
        title = "".join(c for c in (work.get("display_name") or "").lower() if c.isalnum())
        key = title or i  # Keep untitled works separate.
        rank = (
            work.get("type") in {"article", "review", "book-chapter"},
            len(inverted_abstract(work.get("abstract_inverted_index"))),
            work.get("publication_year") or 0,
        )
        if key not in best or rank > best[key][0]:
            best[key] = (rank, work)
    return sorted((work for _, work in best.values()), key=lambda work: work.get("publication_year") or 0, reverse=True)


def select_central_works(works, orcid, max_selected=25, max_authors=5):
    """Select half by citations (rounded up), then fill by recency; newest first.

    Evidence requires the target ORCID, at least 250 abstract characters, and
    at most max_authors authors or first/last authorship. Abstracts retain up to
    1800 characters each.
    """
    if max_selected <= 0:
        return []
    qualifying = []
    newest = sorted(works, key=lambda work: (
        work.get("publication_year") or 0, work.get("publication_date") or ""
    ), reverse=True)
    for work in newest:
        if authorship_for_target(work, orcid) is None:
            continue
        abstract = inverted_abstract(work.get("abstract_inverted_index"))
        if len(abstract) < 250:
            continue
        author_count = len(work.get("authorships") or [])
        position = author_position(work, orcid)
        if author_count > max_authors and position not in {"first", "last"}:
            continue
        venue = ""
        primary = work.get("primary_location") or {}
        if primary.get("source"):
            venue = primary["source"].get("display_name") or ""
        qualifying.append(
            {
                "year": work.get("publication_year"),
                "title": work.get("display_name") or "",
                "venue": venue,
                "doi": work.get("doi") or "",
                "author_position": position,
                "author_count": author_count,
                "orcid_confirmed": True,
                "cited_by_count": work.get("cited_by_count") or 0,
                "abstract": abstract[:1800],
            }
        )
    ranked = sorted(enumerate(qualifying), key=lambda pair: pair[1]["cited_by_count"],
                    reverse=True)
    selected = {i for i, _ in ranked[:(max_selected + 1) // 2]}
    selected.update([i for i in range(len(qualifying)) if i not in selected]
                    [:max_selected - len(selected)])
    return [item for i, item in enumerate(qualifying) if i in selected]


def evidence_text(row, orcid_meta, author, selected):
    # For people pulled from external sources (ReScience board, R2 sheet,
    # replication-project authorship) the projects/roles columns carry the SOURCE,
    # not FORRT involvement — label them neutrally so the profiler does not invent
    # a FORRT affiliation.
    is_external = row.get("source_url", "") == "external-source"
    proj_label = "Source (surfaced this person; NOT necessarily FORRT)" if is_external else "FORRT projects"
    role_label = "Source role" if is_external else "FORRT roles"
    parts = [
        f"Name: {row['name']}",
        f"ORCID: {row.get('orcid', '')}",
        f"{proj_label}: {row.get('forrt_projects', '')}",
        f"{role_label}: {row.get('forrt_roles', '')}",
    ]
    if author:
        parts.append(f"OpenAlex author: {author.get('display_name', '')} ({author.get('id', '')})")
        inst = "; ".join(i.get("display_name", "") for i in (author.get("last_known_institutions") or []) if i.get("display_name"))
        if inst:
            parts.append(f"Last known institutions: {inst}")
    if orcid_meta["employments"]:
        parts.append(f"ORCID employments: {orcid_meta['employments']}")
    if orcid_meta["keywords"]:
        parts.append(f"ORCID keywords: {orcid_meta['keywords']}")
    for item in selected:
        parts.append(
            "\n".join(
                [
                    f"Work: {item['year']} | {item['title']}",
                    f"Venue: {item['venue']} | Position: {item['author_position']} of {item['author_count']}",
                    f"Abstract: {item['abstract']}",
                ]
            )
        )
    return "\n\n".join(parts)


def main():
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("work/forrt_reviewers_seed.csv")
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("work/forrt_reviewers_evidence.csv")
    limit = int(sys.argv[3]) if len(sys.argv) > 3 else 0

    with src.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    out_rows = []
    for idx, row in enumerate(rows, 1):
        if limit and idx > limit:
            break
        orcid = row.get("orcid", "").strip()
        if not orcid:
            continue
        orcid_meta = compact_orcid_record(orcid)
        time.sleep(0.08)
        author = author_by_orcid(orcid)
        time.sleep(0.08)
        works = deduplicate_works(works_for_orcid(orcid))
        selected = select_central_works(works, orcid)
        time.sleep(0.08)
        new = dict(row)
        new["openalex_id"] = author.get("id", "") if author else ""
        if not new.get("affiliation") and author:
            new["affiliation"] = "; ".join(i.get("display_name", "") for i in (author.get("last_known_institutions") or []) if i.get("display_name"))
        new["orcid_keywords"] = orcid_meta["keywords"]
        new["orcid_employments"] = orcid_meta["employments"]
        new["orcid_websites"] = orcid_meta["websites"]
        new["works_total_attributed"] = len(works)
        new["works_orcid_confirmed"] = sum(1 for work in works if authorship_for_target(work, orcid) is not None)
        new["central_works_count"] = len(selected)
        new["central_works_json"] = json.dumps(selected, ensure_ascii=False)
        new["evidence_text"] = evidence_text(row, orcid_meta, author, selected)
        new["llm_profile"] = ""
        new["fetched_at"] = datetime.now(timezone.utc).isoformat()
        out_rows.append(new)
        print(f"{idx}/{len(rows)} {row['name']}: {len(selected)} central works", flush=True)
        if len(out_rows) % 20 == 0:
            write_rows(dst, out_rows)

    write_rows(dst, out_rows)
    print(f"Wrote {len(out_rows)} ORCID-backed rows to {dst}")


def write_rows(dst, out_rows):
    if not out_rows:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    with dst.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()))
        writer.writeheader()
        writer.writerows(out_rows)


if __name__ == "__main__":
    main()
