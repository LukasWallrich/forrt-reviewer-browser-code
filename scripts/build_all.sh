#!/usr/bin/env bash
# Full local build of the FORRT reviewer browser data + encrypted payload.
#
# Run from the repo root. Produces public/reviewers.enc.json, which the
# publish-pages workflow deploys. This runs locally (not in CI) because it needs
# Google Sheets auth (Tenzing emails), OpenAI (gpt-6-luna profiles, gpt-5-mini tag
# harmonisation/clustering), a Python venv with sentence-transformers
# (embeddings), and ~25 min of OpenAlex/LLM work.
#
# Prerequisites:
#   - .venv with sentence-transformers + numpy (uv venv .venv && uv pip install ...)
#   - OPENAI_API_KEY in the environment (e.g. source ~/.claude/api_keys.env)
#   - gws CLI authenticated for the Tenzing sheets
#   - access_passwords.csv (label,password; gitignored): one row per group that
#     can unlock the browser (FORRT team, each partner journal)
set -euo pipefail
cd "$(dirname "$0")/.."

test -f access_passwords.csv || { echo "Missing access_passwords.csv (label,password)"; exit 1; }
: "${OPENAI_API_KEY:?set OPENAI_API_KEY}"
PY=.venv/bin/python

echo "1/11 seed (FORRT)"   ; $PY scripts/build_forrt_seed.py data/seed.csv
echo "2/11 extra sources"  ; scripts/fetch_extra_sources.sh
echo "3/11 merge seeds"    ; $PY scripts/merge_seeds.py data/seed.csv data/extra_sources_seed.csv data/seed_all.csv
echo "4/11 evidence"       ; $PY scripts/collect_orcid_evidence.py data/seed_all.csv data/evidence_full.csv
echo "5/11 profiles"      ; $PY scripts/generate_profiles.py data/evidence_full.csv data/profiled_full.csv --skip-existing --yes
echo "6/11 harmonise"     ; $PY scripts/harmonise_tags.py data/profiled_full.csv data/profiled_harmonised.csv
echo "7/11 embed"         ; $PY scripts/embed_reviewers.py data/profiled_harmonised.csv data/reviewers_embedded.csv
echo "8/11 cluster tags"  ; $PY scripts/cluster_tags.py   # -> data/reviewers_final.csv (+ data/tag_clusters.json)
echo "9/11 tenzing emails"; $PY scripts/extract_tenzing_emails.py
echo "10/11 merge emails" ; $PY scripts/fetch_public_emails.py data/reviewers_final.csv data/extra_sources/public_emails.csv data/tenzing_emails.csv data/extra_sources/extra_emails.csv
                            $PY scripts/combine_emails.py data/all_emails.csv data/tenzing_emails.csv data/extra_sources/extra_emails.csv data/extra_sources/public_emails.csv
                            $PY scripts/merge_emails.py data/reviewers_final.csv data/all_emails.csv data/reviewers_with_emails.csv
                            # scrub any incorrect FORRT attribution from external-source profiles (safety net)
                            $PY scripts/clean_forrt_mentions.py data/reviewers_with_emails.csv data/reviewers_cleaned.csv --yes
                            # removals, profile edits and not-notified exclusions from the reviewer notice
                            $PY scripts/notice.py apply data/reviewers_cleaned.csv data/reviewers_published.csv
echo "11/11 encrypt"      ; node scripts/encrypt_reviewer_csv.mjs data/reviewers_published.csv public/reviewers.enc.json access_passwords.csv

echo "Done. Commit public/reviewers.enc.json and push to deploy."
