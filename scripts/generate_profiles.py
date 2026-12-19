#!/usr/bin/env python3
"""Generate reviewer-recruitment profiles for FORRT contributors.

Reads a per-contributor evidence CSV (with an `evidence_text` column assembled
from ORCID-verified metadata + OpenAlex works) and, for each row, calls the
OpenAI Chat Completions API (default gpt-6-luna, reasoning_effort=low, strict
json_schema structured output, no temperature, max_completion_tokens=2000) to
produce a structured reviewer profile. The evidence block keeps up to 60000
characters, enough for 25 central works. evidence_strength is set by a fixed
rule (see evidence_strength()), not by the model. Results are written back into
the CSV.

CLI:
    generate_profiles.py INPUT_CSV OUTPUT_CSV \
        [--model gpt-6-luna] [--reasoning-effort low] \
        [--limit N] [--skip-existing] [--yes]

Output columns added/overwritten:
    llm_profile, research_topics (;-joined expertise_tags),
    methods_tags (;-joined), disciplines (;-joined),
    fit_notes (reviewer_fit_notes), evidence_strength, profile_error,
    profile_key (hash of model, effort, prompt and schema; used by --skip-existing)
"""
import argparse
import csv
import hashlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.request import Request, urlopen
import urllib.error

csv.field_size_limit(sys.maxsize)

API_URL = "https://api.openai.com/v1/chat/completions"
EVIDENCE_TRUNC = 60000
MAX_WORKERS = 8
CHECKPOINT_EVERY = 20

# Standard per-1M-token USD pricing; cached prompt tokens use discounted rates.
# https://developers.openai.com/api/docs/pricing
PRICING = {
    "gpt-5-mini": {"in": 0.25, "cached_in": 0.025, "out": 2.00},
    "gpt-5-nano": {"in": 0.05, "cached_in": 0.005, "out": 0.40},
    "gpt-6-luna": {"in": 0.10, "cached_in": 0.01, "out": 0.50},
}
DEFAULT_PRICING = {"in": 0.25, "out": 2.00}

DISCIPLINES = [
    "psychology", "neuroscience", "economics", "sociology", "political science",
    "linguistics", "education", "medicine/health", "biology",
    "computer science/AI", "statistics/methods", "other",
]

SYSTEM_PROMPT = (
    "You are an expert research-staffing assistant building reviewer "
    "profiles used to recruit peer reviewers for replication and open-science "
    "studies. You are given an evidence block about one person, assembled "
    "ONLY from ORCID-verified metadata and OpenAlex works. Base everything you "
    "write STRICTLY on that evidence. Do not infer anything from the person's "
    "name, gender, or nationality. Do not flatter.\n\n"
    "State what the evidence shows. Do not add caveats about what it does not "
    "show (e.g. 'the evidence does not establish...', 'depth is limited'), and do "
    "not hedge: editors see a separate evidence-strength label.\n\n"
    "CRITICAL: The evidence lists the SOURCE that surfaced this person (e.g. a "
    "FORRT project, another journal's editorial board such as ReScience C, or "
    "authorship on a replication project). Describe that role accurately using "
    "the exact source named. Do NOT state or imply the person is affiliated "
    "with, part of, contributes to, or acts 'via' FORRT unless the source is "
    "itself an explicit FORRT contributor role. Never attach the word 'FORRT' "
    "to a non-FORRT source (e.g. never write 'ReScience C via FORRT' or "
    "\"FORRT's ReScience C\").\n\n"
    "Never use gendered pronouns; refer to the contributor by name or as 'they'.\n\n"
    "Return a JSON object with these fields:\n"
    "- profile: a 60-100 word reviewer-recruitment profile grounded ONLY in the "
    "evidence (research areas, methods, seniority signals).\n"
    "- expertise_tags: 4-10 short lowercase topic phrases. Prefer GENERAL, CANONICAL "
    "field/topic terms (e.g. 'social psychology', 'meta-analysis') over paper-specific "
    "phrases, because these are later harmonised across the whole corpus and used for filtering.\n"
    "- methods_tags: 2-6 lowercase method/skill phrases (e.g. 'multilevel modeling', "
    "'systematic review', 'eeg').\n"
    "- disciplines: 1-3 values chosen ONLY from this controlled list: "
    + ", ".join(DISCIPLINES) + ".\n"
    "- reviewer_fit_notes: 1-2 sentences on what the person could review in "
    "replication studies specifically (designs, methods, topics, open-science "
    "involvement).\n\n"
    "Keep tags lowercase, canonical, and free of duplicates."
)

JSON_SCHEMA = {
    "name": "reviewer_profile",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "profile": {"type": "string"},
            "expertise_tags": {
                "type": "array", "items": {"type": "string"},
                "minItems": 4, "maxItems": 10,
            },
            "methods_tags": {
                "type": "array", "items": {"type": "string"},
                "minItems": 2, "maxItems": 6,
            },
            "disciplines": {
                "type": "array",
                "items": {"type": "string", "enum": DISCIPLINES},
                "minItems": 1, "maxItems": 3,
            },
            "reviewer_fit_notes": {"type": "string"},
        },
        "required": [
            "profile", "expertise_tags", "methods_tags",
            "disciplines", "reviewer_fit_notes",
        ],
    },
}

OUTPUT_COLS = [
    "llm_profile", "research_topics", "methods_tags",
    "disciplines", "fit_notes", "evidence_strength", "profile_error", "profile_key",
]

LEVELS = ["thin", "moderate", "strong"]
LEAD_ROLES = {"project-lead", "project-co-lead", "project-manager", "supervision", "director"}
STRONG_SOURCES = ("ReScience C (Editors-in-Chief)", "ReScience C (Associate Editors)",
                  "R2 Editorial Board", "R2 Advisory Board", "Replication project author:")


def evidence_strength(row):
    """Floor from central works (0 thin, 1-9 moderate, 10+ strong), raised one
    level for substantial project evidence: a lead role, 3+ FORRT projects, an
    editorial role at ReScience C or R2, or authorship of a large-scale
    replication project."""
    works = int(row.get("central_works_count") or 0)
    level = 0 if works == 0 else 1 if works < 10 else 2
    projects = [p.strip() for p in (row.get("forrt_projects") or "").split(";") if p.strip()]
    roles = {r.strip() for r in (row.get("forrt_roles") or "").split(";")}
    if row.get("source_url") == "external-source":
        substantial = any(p.startswith(STRONG_SOURCES) for p in projects)
    else:
        substantial = bool(roles & LEAD_ROLES) or len(projects) >= 3
    return LEVELS[min(level + substantial, 2)]


# The prompt forbids gendered pronouns, but models occasionally use them anyway.
GENDERED = re.compile(r"\b(he|she|his|her|hers|him|himself|herself)\b", re.I)


def has_gendered_pronoun(profile, fit_notes):
    return bool(GENDERED.search(f"{profile} {fit_notes}"))


def profile_key(model, reasoning_effort):
    """Changes whenever the model, effort, prompt or schema changes."""
    spec = json.dumps([model, reasoning_effort, SYSTEM_PROMPT, JSON_SCHEMA], sort_keys=True)
    return hashlib.sha256(spec.encode()).hexdigest()[:16]


def call_model(evidence_text, model, api_key, reasoning_effort="minimal"):
    user_prompt = (
        "Evidence block for one candidate reviewer:\n\n"
        + (evidence_text or "")[:EVIDENCE_TRUNC]
        + "\n\nProduce the reviewer profile JSON now."
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "reasoning_effort": reasoning_effort,
        "max_completion_tokens": 2000,
        "response_format": {"type": "json_schema", "json_schema": JSON_SCHEMA},
    }
    req = Request(
        API_URL, data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body


def process_row(row, model, api_key, retries=2, reasoning_effort="minimal"):
    """Call the model with simple retry on transient errors. Returns
    (result_dict_or_None, usage_dict, error_str_or_None)."""
    last_err = None
    for attempt in range(retries + 1):
        try:
            body = call_model(row.get("evidence_text", ""), model, api_key,
                              reasoning_effort=reasoning_effort)
            usage = body.get("usage", {}) or {}
            content = body["choices"][0]["message"]["content"]
            result = json.loads(content)
            if has_gendered_pronoun(result.get("profile", ""), result.get("reviewer_fit_notes", "")):
                last_err = "gendered pronoun in output"
                if attempt < retries:
                    continue
                return None, {}, last_err
            return result, usage, None
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", "replace")
            last_err = f"HTTP {he.code}: {err_body[:300]}"
            # 429 / 5xx: back off and retry; 4xx client errors: no point retrying
            if he.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return None, {}, last_err
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return None, {}, last_err
    return None, {}, last_err


def apply_result(row, result, error):
    if error is not None:
        row["profile_error"] = error
        # leave any prior profile columns as-is; ensure columns exist
        for c in OUTPUT_COLS:
            row.setdefault(c, "")
        row["profile_error"] = error
        return
    row["llm_profile"] = result.get("profile", "")
    row["research_topics"] = "; ".join(result.get("expertise_tags", []))
    row["methods_tags"] = "; ".join(result.get("methods_tags", []))
    row["disciplines"] = "; ".join(result.get("disciplines", []))
    row["fit_notes"] = result.get("reviewer_fit_notes", "")
    row["profile_error"] = ""


def cost_of(usage, model):
    p = PRICING.get(model, DEFAULT_PRICING)
    pin = usage.get("prompt_tokens") or 0
    pout = usage.get("completion_tokens") or 0
    cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    return ((pin - cached) * p["in"] + cached * p.get("cached_in", p["in"])
            + pout * p["out"]) / 1_000_000


def write_rows(path, rows, fieldnames):
    tmp = str(path) + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_csv")
    parser.add_argument("output_csv")
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--reasoning-effort", default="low",
                        choices=["none", "minimal", "low", "medium", "high", "xhigh", "max"],
                        help="Model-supported reasoning effort (gpt-6-luna: none or low, not minimal).")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--skip-existing", action="store_true",
                        help="Reuse profiles from the OUTPUT csv when evidence, model, effort, prompt and schema are unchanged.")
    parser.add_argument("--yes", action="store_true",
                        help="Skip interactive cost/volume confirmation.")
    args = parser.parse_args()

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("ERROR: OPENAI_API_KEY not set. Run: set -a; source ~/.claude/api_keys.env; set +a",
              file=sys.stderr)
        sys.exit(1)

    with Path(args.input_csv).open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        in_fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    # Reuse existing profiles only when evidence and profile_key are unchanged.
    key_now = profile_key(args.model, args.reasoning_effort)
    existing = {}
    if args.skip_existing and Path(args.output_csv).exists():
        with Path(args.output_csv).open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                key = r.get("orcid") or r.get("name")
                if key:
                    existing[key] = r

    fieldnames = in_fieldnames + [c for c in OUTPUT_COLS if c not in in_fieldnames]

    # Ensure all output columns exist on every row; merge existing where skipping.
    for row in rows:
        for c in OUTPUT_COLS:
            row.setdefault(c, "")
        if args.skip_existing:
            key = row.get("orcid") or row.get("name")
            prev = existing.get(key)
            reuse = (prev and prev.get("llm_profile") and prev.get("profile_key") == key_now
                     and prev.get("evidence_text") == row.get("evidence_text")
                     and not has_gendered_pronoun(prev.get("llm_profile"), prev.get("fit_notes")))
            for c in OUTPUT_COLS:
                row[c] = prev.get(c, "") if reuse else ""

    if args.limit:
        rows = rows[:args.limit]

    todo = []
    for i, row in enumerate(rows):
        if args.skip_existing and row.get("llm_profile"):
            continue
        todo.append((i, row))

    total = len(rows)
    print(f"Loaded {total} rows from {args.input_csv}. "
          f"{len(todo)} to profile with {args.model} "
          f"(reasoning_effort={args.reasoning_effort}, skip_existing={args.skip_existing}).")

    if not args.yes and todo:
        est = len(todo) * 0.0011
        ans = input(f"About to profile {len(todo)} rows (~${est:.2f}). Continue? [y/N] ")
        if ans.lower() not in {"y", "yes"}:
            raise SystemExit("Cancelled.")

    lock = threading.Lock()
    stats = {"done": 0, "errors": 0, "in_tok": 0, "out_tok": 0, "cost": 0.0}
    t0 = time.time()

    def run_one(item):
        idx, row = item
        result, usage, error = process_row(row, args.model, api_key,
                                          reasoning_effort=args.reasoning_effort)
        return idx, row, result, usage, error

    completed = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = [ex.submit(run_one, item) for item in todo]
        for fut in as_completed(futures):
            idx, row, result, usage, error = fut.result()
            with lock:
                apply_result(row, result, error)
                if error is None:
                    row["profile_key"] = key_now
                stats["done"] += 1
                if error is not None:
                    stats["errors"] += 1
                else:
                    stats["in_tok"] += usage.get("prompt_tokens") or 0
                    stats["out_tok"] += usage.get("completion_tokens") or 0
                    stats["cost"] += cost_of(usage, args.model)
                completed += 1
                name = row.get("name", "?")
                if error is not None:
                    print(f"[{stats['done']}/{len(todo)}] ERROR {name}: {error[:120]}",
                          flush=True)
                else:
                    print(f"[{stats['done']}/{len(todo)}] ok {name} "
                          f"(cum in={stats['in_tok']} out={stats['out_tok']} "
                          f"${stats['cost']:.4f})", flush=True)
                if completed % CHECKPOINT_EVERY == 0:
                    write_rows(args.output_csv, rows, fieldnames)
                    print(f"    ...checkpoint written ({completed} completed)", flush=True)

    for row in rows:
        row["evidence_strength"] = evidence_strength(row)
    write_rows(args.output_csv, rows, fieldnames)
    elapsed = time.time() - t0
    print(f"\n=== DONE ===")
    print(f"Rows profiled this run: {stats['done']}  errors: {stats['errors']}")
    print(f"Tokens: in={stats['in_tok']} out={stats['out_tok']}")
    print(f"TOTAL COST this run: ${stats['cost']:.4f}  ({elapsed:.0f}s)")
    print(f"Wrote {len(rows)} rows to {args.output_csv}")


if __name__ == "__main__":
    main()
