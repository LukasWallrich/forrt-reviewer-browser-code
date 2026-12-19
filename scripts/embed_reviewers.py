#!/usr/bin/env python3
"""Embed FORRT reviewer evidence with BAAI/bge-small-en-v1.5 for the browser tool.

Each central work is a separate title + full stored abstract segment; ORCID
keywords form one additional segment. Names are excluded. Reviewers without
usable works get a FORRT project text segment. Segments are batch-encoded with
bge-small (CLS pooling, up to 512 tokens per segment), normalized, averaged per
reviewer, renormalized, and int8-quantized with a per-vector scale for the
encrypted payload.

Design decisions validated in scripts/experiment_embeddings.py and
data/embedding_experiment_results.md:
  - model BAAI/bge-small-en-v1.5, normalized
  - reviewer documents get NO query instruction prefix (only the pasted query does)
  - int8 per-vector quantization: ~384 bytes/vector, cosine 0.999 vs fp32

Added columns:
  embedding        base64 of int8 quantized vector (little-endian bytes)
  embedding_scale  float; dequantize in JS as (int8 / 127) * scale
  embedding_dim    vector dimension (384)
  doc_len          total characters supplied across the reviewer's segments
  doc_fallback     "1" if FORRT project text substitutes for works, else "0"

Run with the repo venv:
    .venv/bin/python scripts/embed_reviewers.py INPUT_CSV OUTPUT_CSV
"""
import argparse
import base64
import csv
import json
import sys

import numpy as np

csv.field_size_limit(sys.maxsize)

BGE_MODEL = "BAAI/bge-small-en-v1.5"
FALLBACK_CHARS = 4000

NEW_COLS = ["embedding", "embedding_scale", "embedding_dim", "doc_len", "doc_fallback"]


def build_segments(row):
    """Return name-free work/keyword segments and whether works need fallback."""
    parts = []
    try:
        works = json.loads(row.get("central_works_json") or "[]")
    except (json.JSONDecodeError, TypeError):
        works = []
    for w in works:
        title = (str(w.get("title") or "")).strip()
        abstract = (str(w.get("abstract") or "")).strip()
        seg = title
        if abstract:
            seg = f"{title}. {abstract}" if title else abstract
        if seg:
            parts.append(seg)
    is_fallback = not parts
    if is_fallback:
        fallback = (row.get("forrt_projects") or "").strip() or "reviewer"
        parts.append(fallback[:FALLBACK_CHARS])
    kw = (row.get("orcid_keywords") or "").strip()
    if kw:
        parts.append(kw)
    return parts, is_fallback


def encode_reviewers(model, segments):
    """Batch-encode normalized segments, then average and normalize per reviewer."""
    texts = [text for parts in segments for text in parts]
    vectors = np.asarray(model.encode(
        texts, batch_size=32, normalize_embeddings=True, show_progress_bar=True
    ), dtype=np.float32)
    means = []
    offset = 0
    for parts in segments:
        means.append(vectors[offset:offset + len(parts)].mean(axis=0))
        offset += len(parts)
    means = np.asarray(means, dtype=np.float32)
    norms = np.linalg.norm(means, axis=1, keepdims=True)
    return means / np.maximum(norms, 1e-12)


def quantize_int8(vec):
    """Per-vector int8 quantization. Returns (base64 bytes, scale float).

    Dequantize as (int8 / 127) * scale.
    """
    scale = float(np.max(np.abs(vec)))
    if scale <= 0:
        scale = 1.0
    q = np.clip(np.round(vec / scale * 127.0), -127, 127).astype(np.int8)
    return base64.b64encode(q.tobytes()).decode("ascii"), scale


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_csv")
    parser.add_argument("output_csv")
    parser.add_argument("--model", default=BGE_MODEL)
    args = parser.parse_args()

    with open(args.input_csv, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        in_fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    segments = []
    fallbacks = []
    for row in rows:
        parts, is_fb = build_segments(row)
        segments.append(parts)
        fallbacks.append(is_fb)

    n_fb = sum(fallbacks)
    lengths = [sum(len(text) for text in parts) for parts in segments]
    print(
        f"Loaded {len(rows)} contributors. "
        f"Doc lengths: min={min(lengths)}, max={max(lengths)}, mean={int(np.mean(lengths))}. "
        f"Reviewers using project fallback: {n_fb}."
    )

    from sentence_transformers import SentenceTransformer

    print(f"Loading {args.model} ...")
    model = SentenceTransformer(args.model)
    print(f"Embedding {sum(map(len, segments))} segments (normalized) ...")
    vecs = encode_reviewers(model, segments)
    dim = vecs.shape[1]
    print(f"Embedded {vecs.shape[0]} reviewers, dim={dim}.")

    # Quantization fidelity check (cosine of dequantized vs original).
    cos_losses = []
    for row, vec, length, is_fb in zip(rows, vecs, lengths, fallbacks):
        b64, scale = quantize_int8(vec)
        deq = np.frombuffer(base64.b64decode(b64), dtype=np.int8).astype(np.float32) / 127.0 * scale
        denom = (np.linalg.norm(vec) * np.linalg.norm(deq)) or 1.0
        cos_losses.append(float(np.dot(vec, deq) / denom))
        row["embedding"] = b64
        row["embedding_scale"] = f"{scale:.8g}"
        row["embedding_dim"] = str(dim)
        row["doc_len"] = str(length)
        row["doc_fallback"] = "1" if is_fb else "0"

    print(
        f"int8 quantization cosine vs fp32: "
        f"min={min(cos_losses):.5f}, mean={np.mean(cos_losses):.5f}"
    )

    fieldnames = in_fieldnames + [c for c in NEW_COLS if c not in in_fieldnames]
    with open(args.output_csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    approx_kb = len(rows) * dim / 1024.0
    print(
        f"Wrote {len(rows)} rows to {args.output_csv} "
        f"(embedding payload ~{approx_kb:.0f} KB of int8 before base64/encryption)."
    )


if __name__ == "__main__":
    main()
