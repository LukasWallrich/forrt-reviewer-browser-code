#!/usr/bin/env bash
# Gather the three extra reviewer sources and build data/extra_sources_seed.csv.
#   1. R2 recruitment Google Sheet tabs (needs gws auth)
#   2. ReScience C editorial board
#   3. First-5 + last authors of the large-scale replication projects (OpenAlex)
# Then resolve missing ORCIDs (OpenAlex; OPENALEX_API_KEY recommended to avoid 429).
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
DIR=data/extra_sources
mkdir -p "$DIR"

SHEET_ID=$($PY -c 'import json; print(json.load(open("config.json"))["r2_recruitment_sheet_id"])')

echo "1/5 dump Google Sheet tabs"
for tab in "Editorial Board" "Advisory Board" "R2 Associates" "Potential Reviewers"; do
  fn=$(echo "$tab" | tr ' ' '_')
  gws sheets spreadsheets values get \
    --params "{\"spreadsheetId\":\"$SHEET_ID\",\"range\":\"$tab!A1:AB1016\"}" \
    --format json 2>/dev/null | grep -v keyring > "$DIR/raw_sheet_${fn}.json"
done

echo "2/5 fetch ReScience board"
curl -sL "https://rescience.github.io/board/" -o "$DIR/raw_rescience.html"

echo "3/5 parse people lists"
$PY scripts/extract_sheet_people.py
$PY scripts/extract_rescience.py

echo "4/5 fetch replication-project authors (OpenAlex)"
$PY scripts/fetch_project_authors.py

echo "5/5 resolve ORCIDs + build extra_sources_seed.csv"
$PY scripts/resolve_and_build_extra.py

echo "Done -> data/extra_sources_seed.csv ; $DIR/missing_orcid.csv"
