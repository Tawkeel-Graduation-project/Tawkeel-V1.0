"""Show the app's own log lines next to uvicorn's (SCRUM-462).

uvicorn only sets up its own loggers, so ``logger.info`` lines from ``app.*``
and ``services.*`` (for example the "RAG answer: ... llm_ms=" timing line)
were silently dropped. ``configure_logging`` gives those two loggers a
console handler at ``Settings.log_level``. Logs never contain client text.
"""

import logging

APP_LOGGERS = ("app", "services")
_FORMAT = "%(levelname)s:     %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    """Idempotent: safe to call again on reload."""
    resolved = logging.getLevelName(str(level).upper())
    if not isinstance(resolved, int):
        resolved = logging.INFO
    for name in APP_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(resolved)
        if not any(getattr(h, "_tawkeel", False) for h in logger.handlers):
            handler = logging.StreamHandler()
            handler.setFormatter(logging.Formatter(_FORMAT))
            handler._tawkeel = True  # type: ignore[attr-defined]
            logger.addHandler(handler)
