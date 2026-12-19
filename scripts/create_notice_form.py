#!/usr/bin/env python3
"""Create the Google Form reviewers use to correct their profile (once).

Writes notice/form.json with the form ID, the responder URL and the
pre-fill entry ID of each field. If that file exists, the form already exists
and nothing is created.

Usage: create_notice_form.py
"""
import json
import subprocess
from pathlib import Path

OUT = Path("notice/form.json")
TITLE = "FORRT reviewer database: check your profile"
DESCRIPTION = (
    "This form shows the profile we hold for you in the FORRT reviewer database. "
    "Edit any field that is wrong or incomplete, then submit. Fields you leave "
    "unchanged are kept as they are. To clear a field, replace its text with the word none.\n\n"
    "To be removed from the database instead, use the removal link in the email."
)
FIELDS = [
    # (key, title, help text, paragraph?, required?)
    ("token", "Access code", "Filled in for you. Please do not change it.", False, True),
    ("llm_profile", "Profile summary", "A short description of your research and expertise.", True, False),
    ("fit_notes", "Reviewer fit", "A note for editors on what you could review.", True, False),
    ("research_topics", "Research topics", "Separate topics with semicolons.", True, False),
    ("methods_tags", "Methods", "Separate methods with semicolons.", True, False),
    ("email", "Email address for review invitations", "", False, False),
    ("comment", "Anything else we should know?", "", True, False),
]


def gws(*args):
    out = subprocess.run(["gws", *args, "--format", "json"], capture_output=True, text=True, check=True).stdout
    return json.loads(out[out.index("{"):])


def main():
    if OUT.exists():
        print(f"{OUT} exists; form already created.")
        return
    form = gws("forms", "forms", "create", "--json", json.dumps({"info": {"title": TITLE, "documentTitle": TITLE}}))
    requests = [{"updateFormInfo": {"info": {"description": DESCRIPTION}, "updateMask": "description"}}]
    for i, (_, title, help_text, paragraph, required) in enumerate(FIELDS):
        requests.append({"createItem": {"location": {"index": i}, "item": {
            "title": title, "description": help_text,
            "questionItem": {"question": {"required": required, "textQuestion": {"paragraph": paragraph}}},
        }}})
    gws("forms", "forms", "batchUpdate", "--params", json.dumps({"formId": form["formId"]}),
        "--json", json.dumps({"requests": requests}))
    items = gws("forms", "forms", "get", "--params", json.dumps({"formId": form["formId"]}))["items"]
    entries = {key: int(item["questionItem"]["question"]["questionId"], 16) for (key, *_), item in zip(FIELDS, items)}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"formId": form["formId"], "responderUri": form["responderUri"], "entries": entries}, indent=1))
    print(f"Created {form['responderUri']} -> {OUT}")


if __name__ == "__main__":
    main()
