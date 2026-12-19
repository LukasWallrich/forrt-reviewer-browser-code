#!/usr/bin/env python
"""Local (bge-small) vs OpenAI-API embedding comparison for the reviewer browser.

Builds one reviewer document per contributor (name EXCLUDED to avoid name-matching
artifacts), embeds them three ways (bge-small local, text-embedding-3-small,
text-embedding-3-large), ranks 15 contributors against 4 domain-varied query
abstracts, and reports rank agreement between local and API methods.

Run with the repo .venv:
    set -a; source ~/.claude/api_keys.env; set +a
    .venv/bin/python scripts/experiment_embeddings.py
"""
import csv
import json
import os
import sys
import time
import urllib.request

import numpy as np

CSV_PATH = "data/evidence_full.csv"
N_CONTRIBUTORS = 15
DOC_CAP = 4000
ABSTRACT_CHARS = 600
BGE_MODEL = "BAAI/bge-small-en-v1.5"
BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
OPENAI_URL = "https://api.openai.com/v1/embeddings"


def build_document(row):
    """name EXCLUDED; ORCID keywords + each work's title + first ~600 chars abstract."""
    parts = []
    kw = (row.get("orcid_keywords") or "").strip()
    if kw:
        parts.append(kw)
    try:
        works = json.loads(row.get("central_works_json") or "[]")
    except json.JSONDecodeError:
        works = []
    for w in works:
        title = (str(w.get("title") or "")).strip()
        abstract = (str(w.get("abstract") or "")).strip()
        seg = title
        if abstract:
            seg = f"{title}. {abstract[:ABSTRACT_CHARS]}" if title else abstract[:ABSTRACT_CHARS]
        if seg:
            parts.append(seg)
    doc = "\n".join(parts)[:DOC_CAP]
    if not doc.strip():
        # Fallback for contributors with no ORCID keywords and no central works,
        # so the API never receives an empty string. Uses FORRT project areas
        # (still name-free). Applied uniformly to local + API embedding.
        doc = (row.get("forrt_projects") or "reviewer").strip()[:DOC_CAP]
    return doc


def cosine_matrix(query_vec, doc_matrix):
    """query_vec (d,), doc_matrix (n,d) -> (n,) cosine similarities."""
    q = query_vec / (np.linalg.norm(query_vec) + 1e-12)
    d = doc_matrix / (np.linalg.norm(doc_matrix, axis=1, keepdims=True) + 1e-12)
    return d @ q


def spearman(a, b):
    """Spearman rho between two score vectors (a, b are per-item scores)."""
    ra = np.argsort(np.argsort(-np.asarray(a)))
    rb = np.argsort(np.argsort(-np.asarray(b)))
    ra = ra - ra.mean()
    rb = rb - rb.mean()
    denom = np.sqrt((ra**2).sum() * (rb**2).sum())
    return float((ra * rb).sum() / denom) if denom else 0.0


# ---- Test queries: ~150-word replication-style abstracts, different domains ----
QUERIES = {
    "ego_depletion (social psych)": (
        "This preregistered study is a direct replication of the classic ego "
        "depletion effect, testing whether exerting self-control on an initial "
        "task reduces performance on a subsequent unrelated task requiring "
        "willpower. Following the sequential-task paradigm, 320 undergraduate "
        "participants completed either an attention-control task (crossing out "
        "letters while ignoring salient cues) or a matched easy task, before "
        "attempting an ostensibly unsolvable persistence task. We measured "
        "persistence time and error rates as indices of self-regulatory "
        "resource depletion. Contrary to the strength model of self-control, we "
        "found no reliable difference in persistence between conditions, with a "
        "Bayes factor favoring the null. These results add to accumulating "
        "evidence from multi-lab replication efforts that the ego depletion "
        "effect is substantially smaller and less robust than early studies "
        "suggested, raising questions about the reliability of resource-based "
        "accounts of self-regulation and the role of publication bias."
    ),
    "second_language acquisition": (
        "This study replicates and extends research on the effectiveness of "
        "corrective feedback in second language acquisition. Adult learners of "
        "English as a foreign language (N = 180) were randomly assigned to "
        "receive recasts, explicit metalinguistic correction, or no feedback "
        "during communicative speaking tasks targeting the English past tense. "
        "Using a pretest-posttest-delayed-posttest design, we assessed gains in "
        "both oral production accuracy and written grammaticality judgments. "
        "Explicit correction produced the largest and most durable improvements "
        "in learners' knowledge of the target structure, whereas recasts "
        "yielded smaller, less stable gains. Individual differences in working "
        "memory moderated the benefit of implicit feedback. The findings "
        "reinforce the pedagogical value of explicit form-focused instruction "
        "in the language classroom and contribute to ongoing debates about the "
        "interface between implicit and explicit knowledge in instructed second "
        "language learning and bilingual language development."
    ),
    "consumer sustainability behavior": (
        "Across three preregistered experiments, we examine how framing "
        "influences consumers' willingness to adopt sustainable products. "
        "Participants (total N = 1,240) evaluated everyday goods described "
        "either in terms of environmental benefit, financial saving, or social "
        "norm conformity, and reported purchase intentions and willingness to "
        "pay a green premium. Environmental framing increased stated intentions "
        "but did not translate into behavior in an incentive-compatible choice "
        "task, revealing a persistent attitude-behavior gap. Social-norm "
        "framing most reliably shifted actual choices toward the sustainable "
        "option, particularly among participants high in environmental concern. "
        "We discuss implications for green marketing and pro-environmental "
        "behavior change, and highlight the importance of measuring "
        "consequential behavior rather than self-report. The results underscore "
        "how consumer psychology and circular-economy interventions can be "
        "designed to close the gap between sustainability attitudes and "
        "sustainable consumption in the marketplace."
    ),
    "meta-science replication rates": (
        "We report a large-scale meta-scientific analysis of replication "
        "outcomes across the behavioral and social sciences. Aggregating results "
        "from 15 systematic replication projects spanning psychology, "
        "economics, and related fields, we estimate the overall replication "
        "rate, the average decline in effect size from original to replication, "
        "and the predictors of successful replication. Roughly half of the "
        "original findings replicated at conventional significance thresholds, "
        "and replication effect sizes were on average about half the magnitude "
        "of the originals. Original p-values, statistical power, and researcher "
        "prediction markets were meaningful predictors of replicability, whereas "
        "surprising or counterintuitive claims replicated less often. We discuss "
        "implications for research credibility, the reward structure of science, "
        "and the adoption of open-science practices such as preregistration, "
        "registered reports, and data sharing to improve the reliability and "
        "reproducibility of published research."
    ),
}


def embed_local(docs, queries):
    from sentence_transformers import SentenceTransformer

    t0 = time.time()
    model = SentenceTransformer(BGE_MODEL)
    load_t = time.time() - t0
    doc_vecs = model.encode(docs, normalize_embeddings=True, show_progress_bar=False)
    q_texts = [BGE_QUERY_PREFIX + q for q in queries]
    q_vecs = model.encode(q_texts, normalize_embeddings=True, show_progress_bar=False)
    return np.asarray(doc_vecs), np.asarray(q_vecs), load_t


def embed_openai(texts, model):
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("OPENAI_API_KEY not set (run: set -a; source ~/.claude/api_keys.env; set +a)")
    payload = json.dumps({"model": model, "input": texts}).encode()
    req = urllib.request.Request(
        OPENAI_URL,
        data=payload,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as resp:
        data = json.load(resp)
    vecs = [d["embedding"] for d in sorted(data["data"], key=lambda x: x["index"])]
    return np.asarray(vecs, dtype=np.float32)


def rankings_for_method(names, doc_vecs, q_vecs):
    """Return {query_label: [(name, score), ...] sorted desc} and score matrix."""
    out = {}
    score_rows = {}
    for i, label in enumerate(QUERIES):
        sims = cosine_matrix(q_vecs[i], doc_vecs)
        order = np.argsort(-sims)
        out[label] = [(names[j], float(sims[j])) for j in order]
        score_rows[label] = sims
    return out, score_rows


def main():
    with open(CSV_PATH) as f:
        rows = list(csv.DictReader(f))[:N_CONTRIBUTORS]
    names = [r["name"] for r in rows]
    docs = [build_document(r) for r in rows]

    print(f"Loaded {len(rows)} contributors. Doc lengths: "
          f"min={min(len(d) for d in docs)}, max={max(len(d) for d in docs)}, "
          f"mean={int(np.mean([len(d) for d in docs]))}\n")

    query_texts = list(QUERIES.values())

    # LOCAL
    print("== Embedding LOCAL (bge-small) ==")
    t0 = time.time()
    local_docs, local_q, load_t = embed_local(docs, query_texts)
    local_total = time.time() - t0
    print(f"  model load {load_t:.1f}s; total local embed {local_total:.1f}s; dim={local_docs.shape[1]}\n")

    # API
    methods = {}
    methods["bge-small (local)"] = (local_docs, local_q)
    for om in ["text-embedding-3-small", "text-embedding-3-large"]:
        print(f"== Embedding API ({om}) ==")
        t0 = time.time()
        d = embed_openai(docs, om)
        q = embed_openai(query_texts, om)  # bge prefix NOT used for OpenAI
        print(f"  total {time.time()-t0:.1f}s; dim={d.shape[1]}\n")
        methods[om] = (d, q)

    # Rankings
    all_rankings = {}
    all_scores = {}
    for mname, (dv, qv) in methods.items():
        r, s = rankings_for_method(names, dv, qv)
        all_rankings[mname] = r
        all_scores[mname] = s

    lines = []
    lines.append("# Embedding Experiment Results\n")
    lines.append(f"Contributors: {len(rows)} (first {N_CONTRIBUTORS} rows of `{CSV_PATH}`). "
                 "Reviewer document = ORCID keywords + central-work titles + first "
                 f"{ABSTRACT_CHARS} chars of each abstract; name excluded; capped {DOC_CAP} chars.\n")
    lines.append(f"Local model: `{BGE_MODEL}` (normalized, query prefix applied). "
                 "API: OpenAI `text-embedding-3-small` / `-large` (no query prefix).\n")

    for label in QUERIES:
        lines.append(f"\n## Query: {label}\n")
        for mname in methods:
            lines.append(f"\n**{mname}** top 5:\n")
            for rank, (nm, sc) in enumerate(all_rankings[mname][label][:5], 1):
                lines.append(f"{rank}. {nm} ({sc:.3f})")
            print(f"[{mname}] {label}")
            for rank, (nm, sc) in enumerate(all_rankings[mname][label][:5], 1):
                print(f"   {rank}. {nm} ({sc:.3f})")
            print()

    # Agreement: local vs each API method
    lines.append("\n## Rank agreement (local bge-small vs API)\n")
    print("== Rank agreement (local vs API) ==")
    for api in ["text-embedding-3-small", "text-embedding-3-large"]:
        lines.append(f"\n### bge-small vs {api}\n")
        lines.append("| Query | Spearman rho | Top-3 overlap |")
        lines.append("|---|---|---|")
        rhos, ov3 = [], []
        for label in QUERIES:
            s_local = all_scores["bge-small (local)"][label]
            s_api = all_scores[api][label]
            rho = spearman(s_local, s_api)
            top_local = {n for n, _ in all_rankings["bge-small (local)"][label][:3]}
            top_api = {n for n, _ in all_rankings[api][label][:3]}
            overlap = len(top_local & top_api)
            rhos.append(rho)
            ov3.append(overlap)
            lines.append(f"| {label} | {rho:.3f} | {overlap}/3 |")
            print(f"  [{api}] {label}: rho={rho:.3f}, top3 overlap={overlap}/3")
        lines.append(f"| **mean** | {np.mean(rhos):.3f} | {np.mean(ov3):.2f}/3 |")
        print(f"  [{api}] MEAN rho={np.mean(rhos):.3f}, mean top3 overlap={np.mean(ov3):.2f}/3\n")

    # Also small vs large for context
    lines.append("\n### text-embedding-3-small vs -large (API-to-API sanity)\n")
    lines.append("| Query | Spearman rho | Top-3 overlap |")
    lines.append("|---|---|---|")
    for label in QUERIES:
        s_a = all_scores["text-embedding-3-small"][label]
        s_b = all_scores["text-embedding-3-large"][label]
        rho = spearman(s_a, s_b)
        top_a = {n for n, _ in all_rankings["text-embedding-3-small"][label][:3]}
        top_b = {n for n, _ in all_rankings["text-embedding-3-large"][label][:3]}
        lines.append(f"| {label} | {rho:.3f} | {len(top_a & top_b)}/3 |")

    with open("data/embedding_experiment_results.md", "w") as f:
        f.write("\n".join(lines) + "\n")
    print("Wrote data/embedding_experiment_results.md")
    return docs


if __name__ == "__main__":
    main()
