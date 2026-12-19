#!/usr/bin/env python3
"""Remove incorrect FORRT framing from external-source reviewer profiles.

People pulled from the ReScience C board, the R2 recruitment sheet, or
replication-project authorship are NOT FORRT contributors, but the first profile
pass (which labelled every source as a "FORRT project") wrote summaries like
"Editor-in-Chief for ReScience C via FORRT" or "authored a FORRT replication
project". This is factually wrong and offensive.

This script rewrites the `llm_profile` and `fit_notes` of external-source rows
that mention FORRT, using gpt-5-mini to strip the FORRT attribution while keeping
every other fact intact and describing the person via their ACTUAL source. Rows
whose source genuinely is a FORRT project are left untouched.

Usage: clean_forrt_mentions.py IN_CSV OUT_CSV [--yes]
"""
import csv
import json
import os
import sys
import time
import urllib.error
from urllib.request import Request, urlopen

API_URL = "https://api.openai.com/v1/chat/completions"
MODEL = "gpt-5-mini"

SYSTEM = (
    "You copy-edit short researcher blurbs to remove one specific factual error: "
    "an incorrect claim that the person is affiliated with, part of, contributes "
    "to, or acts 'via' FORRT. The person is NOT a FORRT contributor. They were "
    "surfaced by the SOURCE named below (e.g. the ReScience C journal editorial "
    "board, the Replication Research (R2) journal, or authorship on a named "
    "replication project such as Many Labs or CREP). Rewrite the text so it "
    "describes their role through that actual source, with NO mention of FORRT "
    "and no implication of FORRT membership. Change as little as possible: keep "
    "every other fact, the length, the hedges about thin evidence, and the "
    "no-gendered-pronoun style. Never invent new facts. If the source itself is "
    "literally a FORRT project, you may keep an accurate FORRT reference. Return "
    "JSON {\"profile\": ..., \"fit_notes\": ...}."
)

SCHEMA = {
    "name": "cleaned_blurb", "strict": True,
    "schema": {
        "type": "object", "additionalProperties": False,
        "properties": {"profile": {"type": "string"}, "fit_notes": {"type": "string"}},
        "required": ["profile", "fit_notes"],
    },
}


def call(source, profile, fit_notes, api_key):
    user = (f"SOURCE (how this person was surfaced; NOT FORRT unless it literally "
            f"says FORRT): {source}\n\n"
            f"profile:\n{profile}\n\nfit_notes:\n{fit_notes}\n\n"
            f"Return the cleaned JSON now.")
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": user}],
        "reasoning_effort": "minimal",
        "max_completion_tokens": 1200,
        "response_format": {"type": "json_schema", "json_schema": SCHEMA},
    }
    req = Request(API_URL, data=json.dumps(payload).encode("utf-8"),
                  headers={"Authorization": f"Bearer {api_key}",
                           "Content-Type": "application/json"}, method="POST")
    for attempt in range(3):
        try:
            with urlopen(req, timeout=120) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            usage = body.get("usage", {}) or {}
            out = json.loads(body["choices"][0]["message"]["content"])
            return out, usage
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 * (attempt + 1)); continue
            raise
    raise RuntimeError("unreachable")


def main():
    in_csv, out_csv = sys.argv[1], sys.argv[2]
    yes = "--yes" in sys.argv
    api_key = os.environ["OPENAI_API_KEY"]

    rows = list(csv.DictReader(open(in_csv, newline="", encoding="utf-8")))
    fields = list(rows[0].keys())

    def mentions(r):
        return "forrt" in ((r.get("llm_profile") or "") + " " + (r.get("fit_notes") or "")).lower()

    targets = [r for r in rows if r.get("source_url") == "external-source" and mentions(r)]
    print(f"{len(rows)} rows; {len(targets)} external-source rows mention FORRT and will be cleaned.")
    if not yes:
        est = len(targets) * 0.0008
        print(f"Estimated cost ~${est:.2f} with {MODEL}. Re-run with --yes to proceed.")
        return

    in_tok = out_tok = 0
    for i, r in enumerate(targets, 1):
        try:
            out, usage = call(r.get("forrt_projects", ""), r.get("llm_profile", ""),
                              r.get("fit_notes", ""), api_key)
        except Exception as e:
            print(f"  [{i}/{len(targets)}] ERROR {r['name']}: {e}", file=sys.stderr)
            continue
        r["llm_profile"] = out["profile"]
        r["fit_notes"] = out["fit_notes"]
        in_tok += usage.get("prompt_tokens", 0)
        out_tok += usage.get("completion_tokens", 0)
        still = "forrt" in (out["profile"] + " " + out["fit_notes"]).lower()
        flag = "  <-- still mentions FORRT" if still else ""
        if i % 20 == 0 or still:
            print(f"  [{i}/{len(targets)}] {r['name']}{flag}")

    cost = in_tok / 1e6 * 0.25 + out_tok / 1e6 * 2.0
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader(); w.writerows(rows)
    remaining = sum(1 for r in rows if r.get("source_url") == "external-source" and mentions(r))
    print(f"\nWrote {out_csv}. Tokens in={in_tok} out={out_tok} (~${cost:.3f}). "
          f"External-source rows still mentioning FORRT: {remaining}")


if __name__ == "__main__":
    main()
