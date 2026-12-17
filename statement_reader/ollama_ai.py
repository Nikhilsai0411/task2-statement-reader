"""Local Ollama client using the fine-tuned 'statement-mapper' model."""

from __future__ import annotations

import json
import os
from typing import Callable

import httpx

ALLOWED_LABELS = [
    "transaction_date",
    "value_date",
    "narration",
    "reference",
    "debit",
    "credit",
    "amount",
    "balance",
    "ignore",
]

SYSTEM_PROMPT = (
    "Map each bank statement column header to exactly one label from: "
    "transaction_date, value_date, narration, reference, debit, credit, "
    "amount, balance, ignore. Return ONLY valid JSON."
)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_OLLAMA_MODEL = "statement-mapper"


def build_mapping_schema(headers: list[str]) -> dict[str, object]:
    """Build a JSON Schema requiring exact headers as keys and valid role labels as values."""
    clean_headers = [str(h).strip() for h in headers]
    return {
        "type": "object",
        "properties": {
            hdr: {"type": "string", "enum": ALLOWED_LABELS}
            for hdr in clean_headers
        },
        "required": clean_headers,
        "additionalProperties": False,
    }


def label_columns(
    headers: list[str],
    sample_rows: list[list[str]],
    attempt: int = 1,
) -> str:
    """Query the local fine-tuned Ollama model for column-to-label JSON mapping."""
    ollama_url = os.environ.get("OLLAMA_URL", DEFAULT_OLLAMA_URL)
    ollama_model = os.environ.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)

    clean_headers = [str(h).strip() for h in headers]
    rows_for_prompt = sample_rows[:4]
    rows_text = "\n".join(json.dumps(r) for r in rows_for_prompt)

    temperature = 0.0 if attempt <= 1 else min(0.6, 0.25 * (attempt - 1))
    user_content = f"Headers: {json.dumps(clean_headers)}\nSample rows:\n{rows_text}"
    if attempt > 1:
        user_content += (
            "\nNote: Ensure debit/credit or amount, date columns, narration, and balance "
            "are accurately distinguished and consistent with the running balance."
        )

    payload = {
        "model": ollama_model,
        "stream": False,
        "format": build_mapping_schema(clean_headers),
        "options": {
            "temperature": temperature,
            "num_predict": 256,
        },
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }

    try:
        resp = httpx.post(ollama_url, json=payload, timeout=60.0)
        resp.raise_for_status()
        data = resp.json()
        return str(data["message"]["content"]).strip()
    except httpx.HTTPError as exc:
        return (
            f"Could not reach Ollama model '{ollama_model}' at {ollama_url}: {exc}. "
            "Ensure Ollama is running."
        )
    except (KeyError, ValueError, TypeError) as exc:
        return f"Unexpected Ollama response format: {exc}"


def get_default_label_fn() -> Callable[[list[str], list[list[str]], int], str]:
    """Return the active column-labeling backend (defaults to fine-tuned Ollama)."""
    backend = os.environ.get("AI_BACKEND", "ollama").strip().lower()
    if backend == "fake":
        from fake_ai import label_columns as fake_label_columns

        return fake_label_columns
    return label_columns
