"""Editor's notes inside an article's stored text (SCRUM-510).

The law files say what changed an article in a note of its own line:
«(ملاحظة: … المصدر: …)». It can say that a court struck the rule down or that
another court now hears the case, so wherever the text is shortened (the
prompt, the citation card) the notes are kept whole. They are our words, not the
law's: the card shows them outside the quoted text.
"""

from __future__ import annotations

import re

NOTE_START = "(ملاحظة:"
# What the files store for a repealed article instead of its old text:
# «المادة 3 من القانون رقم 25 لسنة 1920 ملغاة.» Also our words.
_REPEAL_NOTICE_RE = re.compile(r"المادة\s+\d+[^.\n]{0,80}?\s+ملغاة\b")


def split_notes(text: str) -> tuple[str, list[str]]:
    """The article without its notes, and the notes in order.

    A note is a whole line, so brackets inside it don't matter. Text without
    notes comes back unchanged.
    """
    if NOTE_START not in text:
        return text, []
    body: list[str] = []
    notes: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith(NOTE_START) and stripped.endswith(")"):
            notes.append(stripped)
        else:
            body.append(line)
    return "\n".join(body).strip(), notes


def law_text_and_notes(text: str) -> tuple[str, list[str]]:
    """For display: the law's own words, and ours without «(ملاحظة: …)» around them.

    A repealed article has no text of its own left: the first part is empty and
    its repeal notice comes first in the notes.
    """
    body, notes = split_notes(text)
    shown = [" ".join(n[len(NOTE_START) : -1].split()) for n in notes]
    if _REPEAL_NOTICE_RE.match(body):
        return "", [" ".join(body.split()), *shown]
    return body, shown
