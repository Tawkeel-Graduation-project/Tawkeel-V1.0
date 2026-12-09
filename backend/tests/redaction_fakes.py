"""Fakes for the placeholder tests (SCRUM-532/533): detection is SCRUM-483."""

from services.llm.redaction import EntityType, Span


class FakeDetector:
    """Finds fixed strings, each with its type; counts its calls."""

    def __init__(self, values: dict[str, EntityType] | None = None) -> None:
        self.values = dict(values or {})
        self.calls = 0

    def detect(self, text: str) -> list[Span]:
        self.calls += 1
        spans = []
        for value, entity_type in self.values.items():
            start = text.find(value)
            while start != -1:
                spans.append(Span(entity_type, start, start + len(value), value))
                start = text.find(value, start + 1)
        return spans
