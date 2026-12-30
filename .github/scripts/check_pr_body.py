"""Check that a pull request says which ticket it belongs to and how to deploy it.

Reads the description from the PR_BODY environment variable. The rules are the
ones in .github/pull_request_template.md.
"""

import os
import re
import sys

TICKET = re.compile(r"^\W*(?:closes|part of)\s+#\d+", re.IGNORECASE | re.MULTILINE)
NO_TICKET = re.compile(r"^\W*no ticket:[ \t]*\S+", re.IGNORECASE | re.MULTILINE)
DEPLOYMENT = re.compile(
    r"^#{2,3}[ \t]*deployment[^\n]*\n(?P<text>.*?)(?=^#{1,3}[ \t]|\Z)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)


def problems(body: str) -> list[str]:
    # Comments are instructions from the template, not answers.
    text = re.sub(r"<!--.*?-->", "", body.replace("\r\n", "\n"), flags=re.DOTALL)
    found = []
    if not (TICKET.search(text) or NO_TICKET.search(text)):
        found.append(
            'No ticket line. Add "Closes #<issue>" if this PR finishes the ticket, '
            '"Part of #<issue>" if some of it is left, or "No ticket: <reason>".'
        )
    section = DEPLOYMENT.search(text)
    if section is None or not section["text"].strip():
        found.append(
            'The "## Deployment" section is missing or empty. If there is nothing '
            'to do, write "Nothing to do beyond the normal deploy."'
        )
    return found


if __name__ == "__main__":
    errors = problems(os.environ.get("PR_BODY", ""))
    for error in errors:
        print(f"::error::{error}")
    if errors:
        print("Edit the PR description to fix this. The check runs again by itself.")
        sys.exit(1)
    print("The PR description is complete.")
