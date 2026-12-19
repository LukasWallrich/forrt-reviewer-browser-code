#!/usr/bin/env python3
"""Experiment: compare gpt-5-mini vs gpt-5-nano for generating reviewer
profiles + harmonisable keywords from per-contributor ORCID/OpenAlex evidence.

Uses the OpenAI Chat Completions endpoint with json_schema structured output.
No temperature param (gpt-5 family only supports default). reasoning_effort=minimal.
Reads first 15 data rows of data/evidence_full.csv; runs each through both models.
Outputs data/profile_experiments.json and data/profile_experiments.md.
"""
import csv
import json
import os
import sys
import time
import urllib.request
import urllib.error

csv.field_size_limit(sys.maxsize)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "data")
EVIDENCE = os.path.join(DATA, "evidence_full.csv")

API_URL = "https://api.openai.com/v1/chat/completions"
API_KEY = os.environ.get("OPENAI_API_KEY")
MODELS = ["gpt-5-mini", "gpt-5-nano"]
N_ROWS = 15
EVIDENCE_TRUNC = 14000

# Approx per-1M-token USD pricing (gpt-5 family, 2025). Used only for projection.
PRICING = {
    "gpt-5-mini": {"in": 0.25, "out": 2.00},
    "gpt-5-nano": {"in": 0.05, "out": 0.40},
}

DISCIPLINES = [
    "psychology", "neuroscience", "economics", "sociology", "political science",
    "linguistics", "education", "medicine/health", "biology",
    "computer science/AI", "statistics/methods", "other",
]

SYSTEM_PROMPT = (
    "You are an expert research-staffing assistant for FORRT, building reviewer "
    "profiles used to recruit peer reviewers for REPLICATION and open-science "
    "studies. You are given an evidence block about one contributor, assembled "
    "ONLY from ORCID-verified metadata and OpenAlex works. Base everything you "
    "write STRICTLY on that evidence. Do not infer anything from the person's "
    "name, gender, or nationality. Do not flatter. If the evidence is thin "
    "(only FORRT/ORCID metadata, few or no confirmed abstracts), say so plainly.\n\n"
    "Return a JSON object with these fields:\n"
    "- profile: a 60-100 word reviewer-recruitment profile grounded ONLY in the "
    "evidence (research areas, methods, seniority signals). If evidence is thin, state it.\n"
    "- expertise_tags: 4-10 short lowercase topic phrases. Prefer GENERAL, CANONICAL "
    "field/topic terms (e.g. 'social psychology', 'meta-analysis') over paper-specific "
    "phrases, because these are later harmonised across the whole corpus and used for filtering.\n"
    "- methods_tags: 2-6 lowercase method/skill phrases (e.g. 'multilevel modeling', "
    "'systematic review', 'eeg').\n"
    "- disciplines: 1-3 values chosen ONLY from this controlled list: "
    + ", ".join(DISCIPLINES) + ".\n"
    "- reviewer_fit_notes: 1-2 sentences on fit for reviewing REPLICATION studies "
    "specifically (methods rigor, open-science involvement).\n"
    "- evidence_strength: one of 'strong' (several ORCID-confirmed abstracts), "
    "'moderate', or 'thin' (FORRT/ORCID metadata only).\n\n"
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
            "evidence_strength": {
                "type": "string", "enum": ["strong", "moderate", "thin"],
            },
        },
        "required": [
            "profile", "expertise_tags", "methods_tags",
            "disciplines", "reviewer_fit_notes", "evidence_strength",
        ],
    },
}


def call_model(model, evidence_text, reasoning_effort="minimal"):
    user_prompt = (
        "Evidence block for one FORRT contributor:\n\n"
        + evidence_text[:EVIDENCE_TRUNC]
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
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        API_URL, data=data,
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    latency = time.time() - t0
    return body, latency


def parse_usage(body):
    u = body.get("usage", {}) or {}
    out = {
        "prompt_tokens": u.get("prompt_tokens"),
        "completion_tokens": u.get("completion_tokens"),
    }
    details = u.get("completion_tokens_details") or {}
    if "reasoning_tokens" in details:
        out["reasoning_tokens"] = details["reasoning_tokens"]
    return out


def load_rows(n):
    rows = []
    with open(EVIDENCE) as f:
        r = csv.DictReader(f)
        for row in r:
            rows.append(row)
            if len(rows) >= n:
                break
    return rows


def main():
    if not API_KEY:
        print("ERROR: OPENAI_API_KEY not set", file=sys.stderr)
        sys.exit(1)

    rows = load_rows(N_ROWS)
    print(f"Loaded {len(rows)} contributor rows.")

    records = []
    for i, row in enumerate(rows, 1):
        name = row.get("name", "")
        orcid = row.get("orcid", "")
        evidence = row.get("evidence_text", "") or ""
        for model in MODELS:
            print(f"[{i}/{len(rows)}] {name!r} -> {model} ...", flush=True)
            rec = {"name": name, "orcid": orcid, "model": model}
            try:
                body, latency = call_model(model, evidence)
                rec["latency_s"] = round(latency, 2)
                rec["usage"] = parse_usage(body)
                content = body["choices"][0]["message"]["content"]
                finish = body["choices"][0].get("finish_reason")
                rec["finish_reason"] = finish
                try:
                    rec["result"] = json.loads(content)
                except json.JSONDecodeError as je:
                    rec["error"] = f"json parse: {je}"
                    rec["raw_content"] = content[:2000]
            except urllib.error.HTTPError as he:
                err_body = he.read().decode("utf-8", "replace")
                rec["error"] = f"HTTP {he.code}: {err_body[:500]}"
                print(f"    HTTP ERROR {he.code}: {err_body[:300]}", flush=True)
            except Exception as e:
                rec["error"] = f"{type(e).__name__}: {e}"
                print(f"    ERROR: {e}", flush=True)
            records.append(rec)
            if "error" not in rec:
                u = rec["usage"]
                print(f"    ok  {rec['latency_s']}s  "
                      f"in={u.get('prompt_tokens')} out={u.get('completion_tokens')} "
                      f"reason={u.get('reasoning_tokens')}", flush=True)

    out_json = os.path.join(DATA, "profile_experiments.json")
    with open(out_json, "w") as f:
        json.dump(records, f, indent=2, ensure_ascii=False)
    print(f"Wrote {out_json}")

    write_markdown(records, rows)
    print_summary(records)


def cost_for(rec):
    if "error" in rec:
        return None
    p = PRICING[rec["model"]]
    u = rec["usage"]
    pin = (u.get("prompt_tokens") or 0)
    pout = (u.get("completion_tokens") or 0)
    return (pin * p["in"] + pout * p["out"]) / 1_000_000


def write_markdown(records, rows):
    from collections import defaultdict
    by_name = defaultdict(dict)
    for rec in records:
        by_name[rec["name"]][rec["model"]] = rec

    lines = ["# Reviewer profile experiment: gpt-5-mini vs gpt-5-nano\n"]
    lines.append(f"First {len(rows)} contributors from `data/evidence_full.csv`. "
                 "reasoning_effort=minimal, json_schema structured output.\n")

    for row in rows:
        name = row["name"]
        lines.append(f"\n## {name}")
        lines.append(f"ORCID {row.get('orcid','')} | "
                     f"works_orcid_confirmed={row.get('works_orcid_confirmed','')} | "
                     f"central_works_count={row.get('central_works_count','')}\n")
        for model in MODELS:
            rec = by_name[name].get(model)
            lines.append(f"### {model}")
            if rec is None:
                lines.append("_(no record)_\n")
                continue
            if "error" in rec:
                lines.append(f"**ERROR:** {rec['error']}\n")
                continue
            res = rec.get("result", {})
            c = cost_for(rec)
            lines.append(f"*latency {rec.get('latency_s')}s | "
                         f"in {rec['usage'].get('prompt_tokens')} / "
                         f"out {rec['usage'].get('completion_tokens')} tok "
                         f"(reasoning {rec['usage'].get('reasoning_tokens')}) | "
                         f"cost ${c:.5f} | strength: {res.get('evidence_strength')}*\n")
            lines.append(f"**Profile:** {res.get('profile','')}\n")
            lines.append(f"**Expertise:** {', '.join(res.get('expertise_tags',[]))}")
            lines.append(f"**Methods:** {', '.join(res.get('methods_tags',[]))}")
            lines.append(f"**Disciplines:** {', '.join(res.get('disciplines',[]))}")
            lines.append(f"**Replication fit:** {res.get('reviewer_fit_notes','')}\n")
    with open(os.path.join(DATA, "profile_experiments.md"), "w") as f:
        f.write("\n".join(lines))
    # assessment section appended by print_summary via a return
    return lines


def print_summary(records):
    from collections import defaultdict
    agg = defaultdict(lambda: {"n": 0, "err": 0, "lat": [], "cost": []})
    for rec in records:
        m = rec["model"]
        agg[m]["n"] += 1
        if "error" in rec:
            agg[m]["err"] += 1
            continue
        agg[m]["lat"].append(rec.get("latency_s", 0))
        c = cost_for(rec)
        if c is not None:
            agg[m]["cost"].append(c)
    print("\n=== SUMMARY ===")
    for m in MODELS:
        a = agg[m]
        n_ok = len(a["cost"])
        mean_lat = sum(a["lat"]) / len(a["lat"]) if a["lat"] else 0
        total_cost = sum(a["cost"])
        mean_cost = total_cost / n_ok if n_ok else 0
        print(f"{m}: n={a['n']} errors={a['err']} mean_lat={mean_lat:.2f}s "
              f"total_spend=${total_cost:.5f} mean_cost/contrib=${mean_cost:.6f} "
              f"proj_495=${mean_cost*495:.2f}")


if __name__ == "__main__":
    main()
