# FORRT Reviewer Browser Source

Source for building a semi-private static FORRT reviewer browser: a pipeline that
assembles reviewer profiles from ORCID and OpenAlex, and a password-protected
static site that lets editors search them and rank them against an abstract.
Licensed under the MIT licence (see `LICENSE`).

The public GitHub Pages repository receives only:

- `index.html`, `remove.html`
- `styles.css`
- `app.js`, `config.js`
- `reviewers.enc.json`

Raw CSVs, emails, ORCID metadata, abstracts, and LLM evidence text remain in the private build workspace and are ignored by git.

## Data Design

Identity enrichment is ORCID-only:

- FORRT contributors are seeded from <https://forrt.org/contributors/>.
- ORCIDs are normalized and validated with checksum logic.
- OpenAlex author records are fetched only with `/authors/orcid:{orcid}`.
- Works are fetched directly with `filter=author.orcid:{orcid}`, independently of the author record (up to 200 in one request, newest publication year first), excluding datasets and peer reviews while retaining software.
- Work counts and central-work selection deduplicate normalized titles, preferring articles, reviews and book chapters, then longer abstracts, then newer publication years. ORCID confirmation uses the retained record's own authorship.
- Works are considered evidence only when the target authorship on the work carries the exact same ORCID.
- Abstract evidence is used only when the contributor is first/last author or the work has at most five authors.
- Central evidence includes up to 25 works with abstracts of at least 250 characters: 13 slots go to the highest OpenAlex citation counts, then the remaining slots go to the newest qualifying works not already selected. The selected list is ordered newest first, retains `cited_by_count`, and stores up to 1800 characters per abstract.
- OpenAlex topics/concepts are not used as expertise evidence.

### Additional reviewer sources

Beyond the FORRT contributor list, the seed is augmented with three external
sources (`scripts/fetch_extra_sources.sh` → `data/extra_sources_seed.csv`, merged
into `data/seed_all.csv` by `scripts/merge_seeds.py`, de-duplicated by ORCID):

- **ReScience C editorial board** (`scripts/extract_rescience.py`) — editors and
  reviewers, most with ORCIDs listed on the board page.
- **R2 (Replication Research) recruitment Google Sheet** — the Editorial Board,
  Advisory Board, R2 Associate sign-up, and Potential Reviewer tabs
  (`scripts/extract_sheet_people.py`).
- **Large-scale replication project authors** — the first-five and last (plus
  corresponding) authors of every project on the FORRT large-scale replication
  projects page, pulled from OpenAlex by DOI (`scripts/fetch_project_authors.py`).

Because everything downstream is keyed on ORCID, people whose ORCID is not given
are resolved against OpenAlex, accepting only a confident single (or
context-disambiguated) match (`scripts/resolve_and_build_extra.py`). Anyone who
cannot be confidently resolved is written to
`data/extra_sources/missing_orcid.csv` for later manual augmentation rather than
being added with a guessed identity. Emails present in the R2 sheet are carried
through in the Tenzing email schema (`data/extra_sources/extra_emails.csv`).

Contact emails are sourced from the FORRT Tenzing contributorship sheets
(`scripts/extract_tenzing_emails.py`) and matched to contributors by ORCID, with
a conservative unique-name fallback (`scripts/merge_emails.py`). When a person
has several candidate emails the primary is chosen by name affinity, which drops
stray wrong-person addresses mistyped into a sheet. People with no sheet email
get a public one where available (`scripts/fetch_public_emails.py`): the email on
their ORCID record, or else the most recent name-matching address in the author
affiliations of Europe PMC papers carrying their ORCID.

The encrypted payload uses an explicit allowlist. It **includes** contributor
emails (behind the password-based AES-GCM encryption) so the team and partner
journals can contact reviewers. People marked `do_not_contact` are left out
entirely. It excludes:

- raw abstracts
- `evidence_text`
- raw works JSON
- ORCID websites

## Semantic Reviewer Matching

The site supports pasting a manuscript abstract to rank contributors by semantic
similarity, fully client-side:

- Each ORCID-confirmed central work is embedded separately as its title and full
  stored abstract with `BAAI/bge-small-en-v1.5` (up to 512 tokens per segment).
  ORCID keywords form an additional segment; FORRT project text substitutes for
  works when none are usable. Names are excluded. Normalized segment vectors
  are averaged, renormalized, and int8-quantized into the encrypted payload.
  `doc_len` records total segment characters supplied to the encoder.
- In the browser, the pasted abstract is embedded with transformers.js
  (`Xenova/bge-small-en-v1.5`, quantized, ~34 MB one-time download) using CLS
  pooling and the bge query prefix, then ranked by cosine similarity (~2 ms).
- Validated against OpenAI `text-embedding-3-small/large`: same top pick on all
  test queries, so no API or proxy is needed (see `data/embedding_experiment_results.md`).

Profiles are generated with `gpt-6-luna` at `--reasoning-effort low` and a
strict JSON schema; profile evidence is capped at 60000 characters, enough for
25 abstracts. The prompt asks for what the evidence shows, without caveats about
what it does not show. `evidence_strength` is set by a fixed rule instead: 0
central works = thin, 1-9 = moderate, 10+ = strong, raised one level for a
FORRT lead role, 3+ FORRT projects, an editorial role at ReScience C or R2, or
authorship of a large-scale replication project. `--skip-existing` reuses a
profile only when the evidence, model, effort, prompt and schema are unchanged.
Tags are harmonised with `gpt-5-mini` by an LLM mapping pass plus
embedding-based clustering with LLM merge verification.

## Reviewer Notice

Before partner journals (JCRE, Meta-Psychology) get access, every reviewer is
emailed a notice with a link to correct their profile and a link to remove
themselves (`notice/email_template.md`).

- `scripts/create_notice_form.py` created the Google Form for profile edits
  (`notice/form.json` holds its ID and pre-fill field IDs).
- `scripts/notice.py recipients data/reviewers_cleaned.csv data/notice/recipients.csv`
  writes the mail-merge list, right before sending. Each reviewer gets a random
  token, kept stable in `notice/tokens.csv`.
- `scripts/notice.py sync-sheet data/notice/recipients.csv` fills the mailer
  workbook (`notice/workbook.json`): Settings (Mode, test recipient, deadline,
  cap, and subject and body from the template) and Recipients. Existing "Sent at"
  stamps are kept.
- `notice/mailer/Code.gs` runs as the notice sender (`notice.sender_address` in
  `config.json`) in a standalone Apps Script project; paste the workbook ID from
  `notice/workbook.json` into its `CONFIG` before deploying it.
  Run `runNoticeMailer` by hand in TEST
  mode to send one sample to the test recipient. To go live, set Mode to `LIVE`
  and run `setupNoticeMailer` once: the hourly trigger then sends to unstamped
  rows within Flora's daily quota until all are sent.
- After sending, `scripts/notice.py mark-sent` copies the stamped ORCIDs to
  `notice/sent_orcids.csv`.
- `site/remove.html?t=<token>` records a removal through the shared FORRT collect
  endpoint (project `forrt-reviewer-notice-2026`).
- `scripts/notice.py apply` runs in the build before encryption. It pulls
  removals and form edits, keeps removed ORCIDs in `notice/removed_orcids.csv`
  (which `merge_seeds.py` also skips), applies the edits, and, once
  `notice/sent_orcids.csv` exists, marks reviewers who were not sent the notice
  (or whose email is listed in `data/notice/bounced.txt`) as `do_not_contact`.
  The encryption step leaves all `do_not_contact` rows out. Give journals their
  passwords only after the notice deadline.

## Configuration

Deployment-specific settings (Google Sheet IDs, the removal endpoint, contact and
sender addresses) live in `config.json` for the scripts and `site/config.js` for
the site. To set up a new deployment, copy `config.example.json` and
`site/config.example.js` and fill them in.

## Code-only Export

The FORRT deployment keeps its config, removal tokens and encrypted payload in a
private repository. `scripts/export_code.sh TARGET` refreshes a code-only copy,
leaving out every path marked `export-ignore` in `.gitattributes`. Commit before
exporting; only committed files are included.

## Build and Deploy

The data build and the deploy are separate. The data build is heavy (~25 min of
OpenAlex/LLM/embedding work) and needs Google Sheets auth for the Tenzing emails,
so it runs **locally**; the deploy is a fast static publish that runs in CI.

**1. Build the data (local).** Produces `public/reviewers.enc.json`. The payload
is AES-256-GCM encrypted with a random data key, and that key is wrapped once per
row of `access_passwords.csv` (`label,password`; gitignored): one password for
the FORRT team and one per partner journal. Any of them unlocks the browser. To
revoke a journal, delete its row and rebuild. The file is safe to commit.

```bash
export OPENAI_API_KEY=...   # gws must also be authenticated
scripts/build_all.sh
```

Each stage can also be run individually (see `scripts/build_all.sh`).

**2. Deploy.** Commit `public/reviewers.enc.json` (and any `site/` changes) and
push to `main`. The `publish-pages` workflow bundles `site/*` with the payload
and publishes to the public Pages repo. A pure site tweak (CSS/JS) redeploys in
seconds without rebuilding the data.

### GitHub Secrets

Only `PAGES_DEPLOY_KEY` is needed (the deploy key for the public Pages repo).
`access_passwords.csv`, `OPENAI_API_KEY`, and Google auth are used by the local
build only, never in CI.

