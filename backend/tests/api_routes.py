"""The API's routes for tests that walk all of them (SCRUM-568).

OpenAPI lists each route once, under /v1. The same routes are also mounted at
the unversioned paths, hidden from the schema, so a walk has to add those.
"""

from app.core.versioning import V1_PREFIX, without_version
from app.main import app

MOUNTS = ("", V1_PREFIX)


def api_operations() -> list[tuple[str, str]]:
    """(METHOD, path) of every documented operation, without the /v1 prefix."""
    app.openapi_schema = None  # rebuild: routes may have been added since
    return sorted(
        (method.upper(), without_version(path))
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    )
