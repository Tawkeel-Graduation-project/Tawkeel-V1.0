"""Editor's notes inside an article's stored text (SCRUM-510).

The law files say what changed an article in a note of its own line:
«(ملاحظة: … المصدر: …)». It can say that a court struck the rule down or that
another court now hears the case, so wherever the text is shortened (the
prompt, the citation card) the notes are kept whole.
"""

from __future__ import annotations

NOTE_START = "(ملاحظة:"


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
