#!/usr/bin/env python3
"""Notice to reviewers before the database is shared with partner journals.

  recipients IN_CSV OUT_CSV
      Assign each reviewer with an email a random token (kept stable in
      notice/tokens.csv) and write the mail-merge list: name, email, removal
      link, and a Google Form link pre-filled with their current profile.
      Run it right before sending, so the pre-filled profiles are current.

  sync-sheet RECIPIENTS_CSV
      Create (once) the notice workbook read by the Flora mailer
      (notice/mailer/Code.gs), share it with Flora, and write its Settings
      (subject and body from notice/email_template.md; Mode, test recipients,
      deadline and cap are kept once set) and Recipients tabs. "Sent at" and
      "Last error" stamps already in the workbook are kept.

  mark-sent
      Add the ORCIDs of workbook rows stamped "Sent at" to
      notice/sent_orcids.csv, the record of who was sent the notice.

  apply IN_CSV OUT_CSV
      Pull removals (FORRT collect endpoint) and profile edits (Google Form),
      then write IN_CSV with them applied:
        - removed reviewers get do_not_contact=removed; their ORCIDs are kept
          in notice/removed_orcids.csv so later rebuilds leave them out;
        - once notice/sent_orcids.csv exists, reviewers not in it, or whose
          email is listed in data/notice/bounced.txt, get
          do_not_contact=not notified;
        - the latest form response per token overwrites profile summary,
          reviewer fit, topics, methods and email ("none" clears a field).
      The encryption step drops every do_not_contact row.
"""
import csv
import json
import secrets
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from project_config import CONFIG

NOTICE = CONFIG["notice"]
ENDPOINT = NOTICE["collect_endpoint"]
PROJECT = NOTICE["collect_project"]
REMOVE_PAGE = NOTICE["remove_page"]
TOKENS = Path("notice/tokens.csv")
SENT = Path("notice/sent_orcids.csv")
REMOVED = Path("notice/removed_orcids.csv")
FORM = json.loads(Path("notice/form.json").read_text())
BOUNCED = Path("data/notice/bounced.txt")
WORKBOOK = Path("notice/workbook.json")
TEMPLATE = Path("notice/email_template.md")
TEMPLATE_HTML = Path("notice/email_template.html")
FLORA = NOTICE["sender_address"]
RECIPIENT_FIELDS = ["name", "first_name", "email", "orcid", "token", "remove_url", "edit_url", "Sent at", "Last error"]
DEFAULT_SETTINGS = {"Mode": "TEST", "Test recipients": NOTICE["test_recipients"], "Deadline": NOTICE["deadline"],
                    "Max emails per run": "50"}
EDITABLE = ["llm_profile", "fit_notes", "research_topics", "methods_tags", "email"]


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(path, rows, fields):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def edit_link(token, row):
    values = {"token": token, **{key: row[key] for key in EDITABLE}}
    query = urllib.parse.urlencode({f"entry.{FORM['entries'][k]}": v for k, v in values.items()})
    return f"{FORM['responderUri']}?usp=pp_url&{query}"


# Names whose family name comes first.
FIRST_NAME_OVERRIDES = {"Hu Chuan-Peng": "Chuan-Peng"}


def first_name(name):
    """First given name, skipping initials ("C. Titus Brown" -> "Titus")."""
    if name in FIRST_NAME_OVERRIDES:
        return FIRST_NAME_OVERRIDES[name]
    parts = name.split()
    given = [p for p in parts[:-1] if len(p.rstrip(".")) > 1 and not p.endswith(".")]
    first = given[0] if given else name
    return first.title() if first.isupper() else first


def recipients(in_csv, out_csv):
    tokens = {r["orcid"]: r["token"] for r in read_csv(TOKENS)} if TOKENS.exists() else {}
    removed = {r["orcid"] for r in read_csv(REMOVED)} if REMOVED.exists() else set()
    out = []
    for row in read_csv(in_csv):
        if not row["email"] or row["orcid"] in removed:
            continue
        token = tokens.setdefault(row["orcid"], secrets.token_urlsafe(9))
        out.append({"name": row["name"], "first_name": first_name(row["name"]), "email": row["email"], "orcid": row["orcid"], "token": token,
                    "remove_url": f"{REMOVE_PAGE}?t={token}", "edit_url": edit_link(token, row)})
    write_csv(TOKENS, [{"orcid": o, "token": t} for o, t in tokens.items()], ["orcid", "token"])
    write_csv(out_csv, out, list(out[0]))
    longest = max(len(r["edit_url"]) for r in out)
    print(f"{len(out)} recipients -> {out_csv}; longest form link {longest} characters")


def form_responses():
    raw = subprocess.run(
        ["gws", "forms", "forms", "responses", "list", "--params", json.dumps({"formId": FORM["formId"]}),
         "--format", "json"], capture_output=True, text=True, check=True).stdout
    by_question = {entry: key for key, entry in FORM["entries"].items()}
    responses = json.loads(raw[raw.index("{"):]).get("responses", [])
    latest = {}
    for resp in sorted(responses, key=lambda r: r["lastSubmittedTime"]):
        answers = {by_question[int(q, 16)]: a["textAnswers"]["answers"][0]["value"].strip()
                   for q, a in resp.get("answers", {}).items() if int(q, 16) in by_question}
        if answers.get("token"):
            latest[answers.pop("token")] = answers
    return latest


def apply(in_csv, out_csv):
    tokens = {r["token"]: r["orcid"] for r in read_csv(TOKENS)} if TOKENS.exists() else {}
    with urllib.request.urlopen(f"{ENDPOINT}?action=rows&project={PROJECT}", timeout=60) as resp:
        rows = json.load(resp)["rows"]
    removed = {r["orcid"] for r in read_csv(REMOVED)} if REMOVED.exists() else set()
    removed |= {tokens[r["itemId"]] for r in rows if r["vote"] == "remove" and r["itemId"] in tokens}
    write_csv(REMOVED, [{"orcid": o} for o in sorted(removed)], ["orcid"])
    edits = {tokens[t]: a for t, a in form_responses().items() if t in tokens}
    notified = {r["orcid"] for r in read_csv(SENT)} if SENT.exists() else set()
    bounced = set(BOUNCED.read_text().lower().split()) if BOUNCED.exists() else set()

    reviewers = read_csv(in_csv)
    counts = {"removed": 0, "not notified": 0, "edited": 0}
    for row in reviewers:
        orcid = row["orcid"]
        for key, value in edits.get(orcid, {}).items():
            if key in EDITABLE and value:
                row[key] = "" if value.lower() == "none" else value
        counts["edited"] += orcid in edits
        if orcid in removed:
            row["do_not_contact"] = "removed"
        elif notified and (orcid not in notified or row["email"].lower() in bounced):
            row["do_not_contact"] = "not notified"
        if row["do_not_contact"] in counts:
            counts[row["do_not_contact"]] += 1
    write_csv(out_csv, reviewers, list(reviewers[0]))
    print(f"{len(reviewers)} reviewers -> {out_csv}; " + ", ".join(f"{k}: {v}" for k, v in counts.items()))


def gws(*args):
    out = subprocess.run(["gws", *args, "--format", "json"], capture_output=True, text=True, check=True).stdout
    return json.loads(out[out.index("{"):])


def sheet_values(sheet_id, tab):
    rows = gws("sheets", "spreadsheets", "values", "get",
               "--params", json.dumps({"spreadsheetId": sheet_id, "range": tab})).get("values", [])
    return [dict(zip(rows[0], r + [""] * (len(rows[0]) - len(r)))) for r in rows[1:]] if rows else []


def write_tab(sheet_id, tab, rows, chunk=100):
    # Written in chunks: one call with all 600+ pre-filled links exceeds the
    # command-line length limit.
    gws("sheets", "spreadsheets", "values", "clear", "--params", json.dumps({"spreadsheetId": sheet_id, "range": tab}))
    for start in range(0, len(rows), chunk):
        gws("sheets", "spreadsheets", "values", "update",
            "--params", json.dumps({"spreadsheetId": sheet_id, "range": f"{tab}!A{start + 1}", "valueInputOption": "RAW"}),
            "--json", json.dumps({"values": rows[start:start + chunk]}))


def sync_sheet(recipients_csv):
    if WORKBOOK.exists():
        sheet_id = json.loads(WORKBOOK.read_text())["id"]
    else:
        book = gws("sheets", "spreadsheets", "create", "--json", json.dumps({
            "properties": {"title": "FORRT reviewer notice: mailer workbook"},
            "sheets": [{"properties": {"title": t}} for t in ["Settings", "Recipients", "Run log"]]}))
        sheet_id = book["spreadsheetId"]
        gws("drive", "permissions", "create",
            "--params", json.dumps({"fileId": sheet_id, "sendNotificationEmail": False}),
            "--json", json.dumps({"role": "writer", "type": "user", "emailAddress": FLORA}))
        write_tab(sheet_id, "Run log", [["Time", "Mode", "Summary"]])
        WORKBOOK.write_text(json.dumps({"id": sheet_id, "url": book["spreadsheetUrl"]}, indent=1))

    settings = DEFAULT_SETTINGS | {r["Setting"]: r["Value"] for r in sheet_values(sheet_id, "Settings")}
    subject, body = TEMPLATE.read_text().split("\n", 1)
    settings |= {"Subject": subject.removeprefix("Subject: "), "Body": body.strip() + "\n",
                 "Body HTML": TEMPLATE_HTML.read_text()}
    write_tab(sheet_id, "Settings", [["Setting", "Value"], *[[k, str(v)] for k, v in settings.items()]])

    stamps = {r["email"]: r for r in sheet_values(sheet_id, "Recipients")}
    rows = [[r.get(f) or stamps.get(r["email"], {}).get(f, "") for f in RECIPIENT_FIELDS]
            for r in read_csv(recipients_csv)]
    write_tab(sheet_id, "Recipients", [RECIPIENT_FIELDS, *rows])
    print(f"{len(rows)} recipients, Mode {settings['Mode']} -> {json.loads(WORKBOOK.read_text())['url']}")


def mark_sent():
    sent = {r["orcid"] for r in read_csv(SENT)} if SENT.exists() else set()
    sheet_id = json.loads(WORKBOOK.read_text())["id"]
    sent |= {r["orcid"] for r in sheet_values(sheet_id, "Recipients") if r["Sent at"]}
    write_csv(SENT, [{"orcid": o} for o in sorted(sent)], ["orcid"])
    print(f"{len(sent)} reviewers recorded as sent the notice -> {SENT}")


if __name__ == "__main__":
    command, *paths = sys.argv[1:]
    {"recipients": recipients, "sync-sheet": sync_sheet, "mark-sent": mark_sent, "apply": apply}[command](*paths)
