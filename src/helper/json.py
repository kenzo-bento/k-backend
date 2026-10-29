import json

def to_json(data) -> str:
    """Serialize Pydantic objects and ordinary Python data."""
    if hasattr(data, "model_dump"):
        data = data.model_dump(mode="json")

    return json.dumps(data, default=str, indent=2)