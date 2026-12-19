#!/usr/bin/env python3
"""Embedding-based tag harmonisation for FORRT reviewer profiles.

Pipeline:
1. Collect distinct expertise (research_topics) and methods (methods_tags) tags
   with corpus frequencies from data/reviewers_embedded.csv (two vocabularies).
2. Embed every tag with BAAI/bge-small-en-v1.5 (normalized, no query prefix).
3. Build candidate merge clusters via connected components of the cosine >= THR
   graph (agglomerative on the tag graph).
4. Verify each multi-tag candidate cluster with gpt-5-mini: it returns, per
   cluster, the sub-groups of tags that genuinely denote the SAME concept.
   Antonyms / distinct concepts / distinct specific methods are NOT merged.
5. For each approved merge group, canonical = most frequent tag (tie: shortest).
6. Write data/tag_clusters.json (variant->canonical for both vocabularies),
   print before/after counts + top-25 canonical tags per vocabulary, and apply
   the mapping to produce data/reviewers_final.csv.

CLI:
    cluster_tags.py [--input data/reviewers_embedded.csv]
                    [--output data/reviewers_final.csv]
                    [--clusters data/tag_clusters.json]
                    [--threshold 0.80] [--model gpt-5-mini]
                    [--reuse] [--no-llm]
"""
import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path
from urllib.request import Request, urlopen

import numpy as np
from sklearn.cluster import AgglomerativeClustering

csv.field_size_limit(sys.maxsize)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "data")

API_URL = "https://api.openai.com/v1/chat/completions"
MODEL_NAME = "BAAI/bge-small-en-v1.5"
# Verified LLM clusters per API call (keeps prompt + output bounded).
CLUSTERS_PER_CALL = 40

SYSTEM_PROMPT = (
    "You harmonise a controlled vocabulary of research-topic / method tags that "
    "were auto-generated across many academic reviewer profiles. You are given "
    "CANDIDATE clusters of tags that are lexically/semantically similar. For each "
    "cluster, decide which tags genuinely denote the SAME underlying concept and "
    "should be merged into one canonical tag.\n\n"
    "MERGE (same concept, different surface form):\n"
    "- UK/US spelling: 'behaviour'/'behavior', 'randomisation'/'randomization'.\n"
    "- singular/plural: 'experiment'/'experiments'.\n"
    "- phrasing / word-order / punctuation variants: 'open science'/'open-science', "
    "'meta analysis'/'meta-analysis'.\n"
    "- abbreviation vs expansion for the SAME thing: 'rct'/'randomized controlled "
    "trial', 'sem'/'structural equation modeling'.\n"
    "- obvious synonyms / near-duplicate phrasings: 'laboratory experiments'/'lab "
    "experiments'.\n\n"
    "DO NOT MERGE:\n"
    "- antonyms or contrasts, INCLUDING confirmatory-vs-exploratory: 'qualitative "
    "research' vs 'quantitative research'; 'confirmatory factor analysis' vs "
    "'exploratory factor analysis' (opposite intent -- keep separate).\n"
    "- distinct specific methods or instruments: 'eeg' vs 'fmri'; 'anova' vs "
    "'regression'; 'interviews' vs 'surveys'.\n"
    "- a specific statistical method vs a research-about-research field that merely "
    "shares a prefix: 'meta-analysis' (a quantitative evidence-synthesis method) is "
    "NOT the same concept as 'meta-research' / 'meta-science' / 'metascience' / "
    "'meta-psychology' (the study of how research is conducted). Never merge "
    "'meta-analysis' with any 'meta-research'/'metascience' variant.\n"
    "- different (sub)disciplines or topics that merely share a word: 'social "
    "psychology' vs 'cognitive psychology'; 'cognitive psychology' vs 'cognitive "
    "neuroscience' vs 'cognitive science' (related but distinct fields -- keep "
    "separate); 'meta-analysis' vs 'systematic review'; 'clinical psychology' vs "
    "'clinical trials'.\n"
    "- broad umbrella vs a specific child concept when they are not interchangeable "
    "(e.g. keep 'face perception' separate from generic 'perception').\n\n"
    "A candidate cluster may legitimately split into several merge groups, or into "
    "none at all (leave singletons out). Only put tags in the same group when you are "
    "confident they mean the same thing. Return EXACT input strings.\n\n"
    "Return JSON: {\"clusters\": [{\"id\": <int>, \"merge_groups\": [[\"tag\", ...], "
    "...]}, ...]}. merge_groups contains only groups of 2+ tags that should merge; "
    "omit tags that stay on their own."
)

RESPONSE_SCHEMA = {
    "name": "merge_decisions",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "clusters": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "merge_groups": {
                            "type": "array",
                            "items": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                    "required": ["id", "merge_groups"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["clusters"],
        "additionalProperties": False,
    },
}


# Deterministic guardrail: tags that denote a distinct concept and must NEVER be
# absorbed into a different canonical, even if the LLM proposes the merge. These
# are cases (verified by eyeballing the largest merge groups) where gpt-5-mini at
# minimal reasoning repeatedly over-merged genuinely distinct methods/disciplines.
PROTECTED_SELF = {
    "expertise": {
        "cognitive neuroscience",  # distinct field from cognitive psychology
        "cognitive science",
    },
    "methods": {
        "exploratory factor analysis",  # opposite intent to confirmatory FA
        "factor analysis",              # umbrella, not == confirmatory FA
    },
}


def enforce_overrides(mapping, label):
    """Force protected tags to map to themselves (undo any over-merge)."""
    for tag in PROTECTED_SELF.get(label, set()):
        if tag in mapping:
            mapping[tag] = tag
    return mapping


def split_tags(cell):
    if not cell:
        return []
    return [t.strip().lower() for t in cell.split(";") if t.strip()]


def collect_tags(rows):
    expertise, methods = Counter(), Counter()
    for row in rows:
        for t in split_tags(row.get("research_topics", "")):
            expertise[t] += 1
        for t in split_tags(row.get("methods_tags", "")):
            methods[t] += 1
    return expertise, methods


def candidate_clusters(tags, embeddings, threshold):
    """Agglomerative complete-linkage clusters where every intra-cluster pair has
    cosine >= threshold. Complete linkage caps cluster diameter, so (unlike
    single-link connected components) similar tags cannot chain into one giant
    blob -- candidate clusters stay small and semantically tight."""
    n = len(tags)
    sims = embeddings @ embeddings.T  # normalized -> cosine
    if n < 2:
        return [[i] for i in range(n)], sims
    dist = 1.0 - sims
    np.fill_diagonal(dist, 0.0)
    dist[dist < 0] = 0.0
    model = AgglomerativeClustering(
        n_clusters=None, metric="precomputed", linkage="complete",
        distance_threshold=1.0 - threshold)
    labels = model.fit_predict(dist)
    comps = [[] for _ in range(labels.max() + 1)]
    for i, lab in enumerate(labels):
        comps[lab].append(i)
    return comps, sims


def canonical_of(group, freq):
    # most frequent tag; tie-break shortest string, then alphabetical
    return sorted(group, key=lambda t: (-freq[t], len(t), t))[0]


def call_llm(batch, model, api_key):
    """batch: list of (cluster_id, [tags]). Returns list of merge-group lists per id."""
    lines = []
    for cid, tags in batch:
        lines.append(f"Cluster {cid}: " + " | ".join(tags))
    user_prompt = (
        "Candidate clusters (tags separated by ' | '). For each cluster id return "
        "the merge groups.\n\n" + "\n".join(lines)
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "reasoning_effort": "minimal",
        "max_completion_tokens": 20000,
        "response_format": {"type": "json_schema", "json_schema": RESPONSE_SCHEMA},
    }
    req = Request(
        API_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=240) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    usage = body.get("usage", {}) or {}
    content = body["choices"][0]["message"]["content"]
    parsed = json.loads(content)
    return parsed.get("clusters", []), usage


def verify_clusters(comps, tags, freq, model, api_key, label):
    """Return {variant: canonical} for approved merges; unmerged tags map to self."""
    idx2tag = {i: t for i, t in enumerate(tags)}
    tagset = set(tags)
    multi = [(cid, [idx2tag[i] for i in comp])
             for cid, comp in enumerate(comps) if len(comp) > 1]
    mapping = {}
    usage_tot = {"prompt_tokens": 0, "completion_tokens": 0}
    approved_groups = []
    print(f"  [{label}] {len(multi)} candidate multi-tag clusters "
          f"(of {len(comps)} components).", flush=True)
    for start in range(0, len(multi), CLUSTERS_PER_CALL):
        batch = multi[start:start + CLUSTERS_PER_CALL]
        results, usage = call_llm(batch, model, api_key)
        usage_tot["prompt_tokens"] += usage.get("prompt_tokens") or 0
        usage_tot["completion_tokens"] += usage.get("completion_tokens") or 0
        for entry in results:
            for grp in entry.get("merge_groups", []):
                clean = [t.strip().lower() for t in grp if t.strip().lower() in tagset]
                clean = list(dict.fromkeys(clean))  # dedup, keep order
                if len(clean) >= 2:
                    approved_groups.append(clean)
        print(f"  [{label}] verified clusters {start+1}-{start+len(batch)} "
              f"/{len(multi)}", flush=True)
    for grp in approved_groups:
        canon = canonical_of(grp, freq)
        for t in grp:
            mapping[t] = canon
    for t in tags:
        mapping.setdefault(t, t)
    enforce_overrides(mapping, label)
    return mapping, usage_tot, approved_groups


def apply_mapping(cell, mapping):
    out, seen = [], set()
    for t in split_tags(cell):
        canon = mapping.get(t, t)
        if canon not in seen:
            seen.add(canon)
            out.append(canon)
    return "; ".join(out)


def cost_of(usage):
    return ((usage.get("prompt_tokens") or 0) * 0.25
            + (usage.get("completion_tokens") or 0) * 2.00) / 1_000_000


def build_vocab(label, counter, embedder, threshold, model, api_key, use_llm):
    tags = sorted(counter, key=lambda t: (-counter[t], t))
    emb = embedder.encode(tags, normalize_embeddings=True,
                          batch_size=128, show_progress_bar=False)
    emb = np.asarray(emb, dtype=np.float32)
    comps, _ = candidate_clusters(tags, emb, threshold)
    n_multi = sum(1 for c in comps if len(c) > 1)
    print(f"[{label}] {len(tags)} tags -> {len(comps)} components "
          f"({n_multi} multi-tag candidates) at cosine>={threshold}", flush=True)
    if use_llm:
        mapping, usage, groups = verify_clusters(
            comps, tags, counter, model, api_key, label)
    else:
        mapping = {t: t for t in tags}
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        groups = []
    return mapping, usage, groups


def report_groups(label, groups, freq, mapping):
    merged = [g for g in groups if len({mapping[t] for t in g}) == 1]
    merged.sort(key=lambda g: -sum(freq[t] for t in g))
    print(f"\n--- {label}: {len(merged)} approved merge groups; "
          f"30 largest (by combined frequency) ---")
    for g in merged[:30]:
        canon = mapping[g[0]]
        detail = ", ".join(f"{t}({freq[t]})" for t in
                           sorted(g, key=lambda t: -freq[t]))
        print(f"  => {canon}: {detail}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--input", default=os.path.join(DATA, "reviewers_embedded.csv"))
    ap.add_argument("--output", default=os.path.join(DATA, "reviewers_final.csv"))
    ap.add_argument("--clusters", default=os.path.join(DATA, "tag_clusters.json"))
    ap.add_argument("--threshold", type=float, default=0.80)
    ap.add_argument("--model", default="gpt-5-mini")
    ap.add_argument("--reuse", action="store_true",
                    help="Reuse existing tag_clusters.json instead of embedding+LLM.")
    ap.add_argument("--no-llm", action="store_true",
                    help="Build candidate clusters but skip LLM verification.")
    args = ap.parse_args()

    with Path(args.input).open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    expertise, methods = collect_tags(rows)
    n_exp_before, n_meth_before = len(expertise), len(methods)
    print(f"Distinct BEFORE: expertise={n_exp_before}, methods={n_meth_before}\n")

    if args.reuse and Path(args.clusters).exists():
        saved = json.load(open(args.clusters))
        exp_map = saved.get("expertise", {})
        meth_map = saved.get("methods", {})
        for t in expertise:
            exp_map.setdefault(t, t)
        for t in methods:
            meth_map.setdefault(t, t)
        enforce_overrides(exp_map, "expertise")
        enforce_overrides(meth_map, "methods")
        with open(args.clusters, "w", encoding="utf-8") as f:
            json.dump({"expertise": exp_map, "methods": meth_map}, f,
                      indent=2, ensure_ascii=False, sort_keys=True)
        usage_e = usage_m = {"prompt_tokens": 0, "completion_tokens": 0}
        exp_groups = meth_groups = []
        print("Reusing existing clusters (overrides applied + re-saved).")
    else:
        api_key = os.environ.get("OPENAI_API_KEY")
        use_llm = not args.no_llm
        if use_llm and not api_key:
            print("ERROR: OPENAI_API_KEY not set.", file=sys.stderr)
            sys.exit(1)
        from sentence_transformers import SentenceTransformer
        print(f"Loading {MODEL_NAME} ...", flush=True)
        embedder = SentenceTransformer(MODEL_NAME)
        exp_map, usage_e, exp_groups = build_vocab(
            "expertise", expertise, embedder, args.threshold,
            args.model, api_key, use_llm)
        meth_map, usage_m, meth_groups = build_vocab(
            "methods", methods, embedder, args.threshold,
            args.model, api_key, use_llm)
        with open(args.clusters, "w", encoding="utf-8") as f:
            json.dump({"expertise": exp_map, "methods": meth_map}, f,
                      indent=2, ensure_ascii=False, sort_keys=True)
        print(f"\nWrote clusters to {args.clusters}")

    # Apply.
    for row in rows:
        row["research_topics"] = apply_mapping(row.get("research_topics", ""), exp_map)
        row["methods_tags"] = apply_mapping(row.get("methods_tags", ""), meth_map)
    with open(args.output, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote final CSV to {args.output}")

    exp_after, meth_after = collect_tags(rows)
    total_cost = cost_of(usage_e) + cost_of(usage_m)
    print("\n=== HARMONISATION REPORT ===")
    print(f"Expertise tags: {n_exp_before} -> {len(exp_after)}")
    print(f"Methods tags:   {n_meth_before} -> {len(meth_after)}")
    print(f"LLM cost: ${total_cost:.4f}")

    if exp_groups:
        report_groups("EXPERTISE", exp_groups, expertise, exp_map)
    if meth_groups:
        report_groups("METHODS", meth_groups, methods, meth_map)

    print("\nTop 25 canonical EXPERTISE tags:")
    for t, c in exp_after.most_common(25):
        print(f"  {c:4d}  {t}")
    print("\nTop 25 canonical METHODS tags:")
    for t, c in meth_after.most_common(25):
        print(f"  {c:4d}  {t}")


if __name__ == "__main__":
    main()
