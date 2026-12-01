"""Print the API's OpenAPI schema as JSON (for the frontend's generated types).

    python -m app.api.openapi > openapi.json

Needs no database: the engine is only created when the app starts serving.
"""
from __future__ import annotations

import json
import sys

from app.api.main import create_app


def main() -> int:
    json.dump(create_app().openapi(), sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
