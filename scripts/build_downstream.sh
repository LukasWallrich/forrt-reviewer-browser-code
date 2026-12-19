#!/usr/bin/env bash
# Run the data pipeline from evidence onward on the merged seed (FORRT + extra
# sources), reusing the existing FORRT seed and Tenzing emails. Assumes
# data/seed_all.csv and data/extra_sources/extra_emails.csv already exist.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${OPENAI_API_KEY:?set OPENAI_API_KEY}"
test -f access_passwords.csv || { echo "Missing access_passwords.csv (label,password)"; exit 1; }
PY=.venv/bin/python

echo "[evidence]"  ; $PY scripts/collect_orcid_evidence.py data/seed_all.csv data/evidence_full.csv
echo "[profiles]"  ; $PY scripts/generate_profiles.py data/evidence_full.csv data/profiled_full.csv --skip-existing --yes
echo "[harmonise]" ; $PY scripts/harmonise_tags.py data/profiled_full.csv data/profiled_harmonised.csv
echo "[embed]"     ; $PY scripts/embed_reviewers.py data/profiled_harmonised.csv data/reviewers_embedded.csv
echo "[cluster]"   ; $PY scripts/cluster_tags.py
echo "[emails]"    ; $PY scripts/fetch_public_emails.py data/reviewers_final.csv data/extra_sources/public_emails.csv data/tenzing_emails.csv data/extra_sources/extra_emails.csv
                     $PY scripts/combine_emails.py data/all_emails.csv data/tenzing_emails.csv data/extra_sources/extra_emails.csv data/extra_sources/public_emails.csv
                     $PY scripts/merge_emails.py data/reviewers_final.csv data/all_emails.csv data/reviewers_with_emails.csv
echo "[de-FORRT]"  ; $PY scripts/clean_forrt_mentions.py data/reviewers_with_emails.csv data/reviewers_cleaned.csv --yes
echo "[notice]"    ; $PY scripts/notice.py apply data/reviewers_cleaned.csv data/reviewers_published.csv
echo "[encrypt]"   ; node scripts/encrypt_reviewer_csv.mjs data/reviewers_published.csv public/reviewers.enc.json access_passwords.csv
echo "DONE"
