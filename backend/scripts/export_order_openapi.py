"""Export the application OpenAPI without connecting to any database."""
import json
from pathlib import Path

from app.main import app


if __name__ == "__main__":
    target = Path(__file__).resolve().parents[2] / "docs" / "ORDER_API.openapi.json"
    target.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("OpenAPI exported (no database connection)")
