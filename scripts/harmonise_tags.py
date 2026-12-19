#!/usr/bin/env python3
"""Corpus-wide tag harmonisation for FORRT reviewer profiles.

1. Collect all distinct expertise_tags (research_topics) and methods_tags from
   a profiled CSV, with frequencies.
2. Ask gpt-5-mini (chunked alphabetically if the list is large) to map variant
   tags to canonical lowercase forms (merge synonyms/near-duplicates, singular
   /plural, UK/US spelling). Save the mapping to data/tag_mapping.json.
3. Apply the mapping -> write a harmonised CSV with cleaned research_topics and
   methods_tags columns (dedup after mapping, preserve order).
4. Report before/after counts and top canonical tags.

CLI:
    harmonise_tags.py [INPUT_CSV] [OUTPUT_CSV] [--model gpt-5-mini]
                      [--mapping data/tag_mapping.json] [--reuse-mapping]
"""
import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path
from urllib.request import Request, urlopen

csv.field_size_limit(sys.maxsize)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "data")

API_URL = "https://api.openai.com/v1/chat/completions"
CHUNK_SIZE = 250  # tags per LLM call

SYSTEM_PROMPT = (
    "You are harmonising a controlled vocabulary of research topic / method tags "
    "generated across many reviewer profiles. You are given a list of distinct "
    "tags with their corpus frequencies. Produce a mapping that merges variants "
    "of the SAME concept onto a single canonical form.\n\n"
    "Rules:\n"
    "- Canonical forms MUST be lowercase.\n"
    "- Merge: US/UK spelling ('behavior'/'behaviour'), singular/plural "
    "('experiment'/'experiments'), obvious synonyms and near-duplicates "
    "('lab experiments'/'laboratory experiments'/'behavioural experiments' when "
    "they denote the same thing), abbreviations vs expansions ('rct'/'randomized "
    "controlled trial'), and trivial punctuation/spacing differences.\n"
    "- When merging, pick the clearest, most standard canonical phrase; prefer the "
    "higher-frequency variant when equally good. When frequencies tie, prefer the "
    "fuller, more standard spelling.\n"
    "- Do NOT merge genuinely distinct concepts (e.g. 'social psychology' vs "
    "'cognitive psychology'; 'meta-analysis' vs 'systematic review').\n"
    "- Every input tag must appear as a key. If a tag is already canonical and has "
    "no better variant, map it to itself.\n\n"
    "Return a JSON object: {\"mapping\": {\"input tag\": \"canonical tag\", ...}} "
    "covering EVERY tag in the input list."
)

MAPPING_SCHEMA = {
    "name": "tag_mapping",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            "mapping": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            }
        },
        "required": ["mapping"],
    },
}


def call_mapping(tags_with_freq, model, api_key):
    tag_lines = "\n".join(f"{t}\t{c}" for t, c in tags_with_freq)
    user_prompt = (
        "Tags (tab-separated: tag<TAB>frequency). Return the JSON mapping for "
        "EVERY tag below.\n\n" + tag_lines
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "reasoning_effort": "minimal",
        "max_completion_tokens": 16000,
        "response_format": {"type": "json_schema", "json_schema": MAPPING_SCHEMA},
    }
    req = Request(
        API_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=180) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    usage = body.get("usage", {}) or {}
    content = body["choices"][0]["message"]["content"]
    return json.loads(content).get("mapping", {}), usage


def split_tags(cell):
    if not cell:
        return []
    return [t.strip().lower() for t in cell.split(";") if t.strip()]


def collect_tags(rows):
    expertise = Counter()
    methods = Counter()
    for row in rows:
        for t in split_tags(row.get("research_topics", "")):
            expertise[t] += 1
        for t in split_tags(row.get("methods_tags", "")):
            methods[t] += 1
    return expertise, methods


def build_mapping(counter, model, api_key, label):
    """Chunk alphabetically and merge per-chunk mappings into one dict."""
    items = sorted(counter.items(), key=lambda kv: kv[0])
    mapping = {}
    usage_tot = {"prompt_tokens": 0, "completion_tokens": 0}
    n_chunks = (len(items) + CHUNK_SIZE - 1) // CHUNK_SIZE
    for ci in range(n_chunks):
        chunk = items[ci * CHUNK_SIZE:(ci + 1) * CHUNK_SIZE]
        print(f"  [{label}] chunk {ci+1}/{n_chunks} ({len(chunk)} tags)...", flush=True)
        m, usage = call_mapping(chunk, model, api_key)
        for k, v in m.items():
            mapping[k.strip().lower()] = (v or k).strip().lower()
        usage_tot["prompt_tokens"] += usage.get("prompt_tokens") or 0
        usage_tot["completion_tokens"] += usage.get("completion_tokens") or 0
    # Ensure every input tag is covered (self-map fallback).
    for t in counter:
        mapping.setdefault(t, t)
    return mapping, usage_tot


def apply_mapping(cell, mapping):
    out = []
    seen = set()
    for t in split_tags(cell):
        canon = mapping.get(t, t)
        if canon not in seen:
            seen.add(canon)
            out.append(canon)
    return "; ".join(out)


def cost_of(usage):
    return ((usage.get("prompt_tokens") or 0) * 0.25
            + (usage.get("completion_tokens") or 0) * 2.00) / 1_000_000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_csv", nargs="?",
                        default=os.path.join(DATA, "profiled_full.csv"))
    parser.add_argument("output_csv", nargs="?",
                        default=os.path.join(DATA, "profiled_harmonised.csv"))
    parser.add_argument("--model", default="gpt-5-mini")
    parser.add_argument("--mapping", default=os.path.join(DATA, "tag_mapping.json"))
    parser.add_argument("--reuse-mapping", action="store_true",
                        help="Reuse an existing tag_mapping.json instead of calling the LLM.")
    args = parser.parse_args()

    api_key = os.environ.get("OPENAI_API_KEY")

    with Path(args.input_csv).open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    expertise, methods = collect_tags(rows)
    n_exp_before = len(expertise)
    n_meth_before = len(methods)
    print(f"Distinct BEFORE: expertise={n_exp_before}, methods={n_meth_before}")

    if args.reuse_mapping and Path(args.mapping).exists():
        with open(args.mapping) as f:
            saved = json.load(f)
        exp_map = saved.get("expertise", {})
        meth_map = saved.get("methods", {})
        # fallback self-maps
        for t in expertise:
            exp_map.setdefault(t, t)
        for t in methods:
            meth_map.setdefault(t, t)
        usage_e = usage_m = {"prompt_tokens": 0, "completion_tokens": 0}
        print("Reusing existing mapping.")
    else:
        if not api_key:
            print("ERROR: OPENAI_API_KEY not set.", file=sys.stderr)
            sys.exit(1)
        print("Building expertise mapping...")
        exp_map, usage_e = build_mapping(expertise, args.model, api_key, "expertise")
        print("Building methods mapping...")
        meth_map, usage_m = build_mapping(methods, args.model, api_key, "methods")
        with open(args.mapping, "w", encoding="utf-8") as f:
            json.dump({"expertise": exp_map, "methods": meth_map}, f,
                      indent=2, ensure_ascii=False, sort_keys=True)
        print(f"Wrote mapping to {args.mapping}")

    # Apply.
    for row in rows:
        row["research_topics"] = apply_mapping(row.get("research_topics", ""), exp_map)
        row["methods_tags"] = apply_mapping(row.get("methods_tags", ""), meth_map)

    with open(args.output_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote harmonised CSV to {args.output_csv}")

    # Recount after.
    exp_after, meth_after = collect_tags(rows)
    n_exp_after = len(exp_after)
    n_meth_after = len(meth_after)

    total_cost = cost_of(usage_e) + cost_of(usage_m)
    print("\n=== HARMONISATION REPORT ===")
    print(f"Expertise tags: {n_exp_before} -> {n_exp_after}")
    print(f"Methods tags:   {n_meth_before} -> {n_meth_after}")
    print(f"Harmonisation LLM cost: ${total_cost:.4f}")
    print("\nTop 30 canonical EXPERTISE tags:")
    for t, c in exp_after.most_common(30):
        print(f"  {c:4d}  {t}")
    print("\nTop 15 canonical METHODS tags:")
    for t, c in meth_after.most_common(15):
        print(f"  {c:4d}  {t}")


if __name__ == "__main__":
    main()
