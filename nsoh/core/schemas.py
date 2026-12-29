"""JSON schemas used for constrained decoding (Ollama `format`) and post-hoc validation."""
from __future__ import annotations

EDIT_SCHEMA = {
    "type": "object",
    "required": ["edits"],
    "properties": {
        "analysis": {"type": "string"},
        "confidence": {"type": "number"},
        "needs": {"type": "array", "items": {"type": "string"}},
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["file", "search", "replace"],
                "properties": {
                    "file": {"type": "string"},
                    "search": {"type": "string"},
                    "replace": {"type": "string"},
                },
            },
        },
    },
}

DECOMPOSE_SCHEMA = {
    "type": "object",
    "required": ["subtasks"],
    "properties": {
        "subtasks": {
            "type": "array",
            "minItems": 1,
            "maxItems": 6,
            "items": {
                "type": "object",
                "required": ["title", "goal"],
                "properties": {
                    "title": {"type": "string"},
                    "goal": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "symbols": {"type": "array", "items": {"type": "string"}},
                },
            },
        }
    },
}


def localize_schema(ids: list[str]) -> dict:
    return {
        "type": "object",
        "required": ["targets"],
        "properties": {
            "rationale": {"type": "string"},
            "targets": {
                "type": "array", "minItems": 1, "maxItems": 4,
                "items": {"type": "string", "enum": ids},
            },
        },
    }
