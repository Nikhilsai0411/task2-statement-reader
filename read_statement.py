"""Command-line tool to read a bank statement and write a normalized CSV."""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from statement_reader.ollama_ai import get_default_label_fn
from statement_reader.parser import StatementParseError, extract_statement_table
from statement_reader.validator import (
    StatementProcessingError,
    process_statement_with_ai,
)


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Parse a CSV or Excel bank statement into a normalized CSV."
    )
    parser.add_argument(
        "--file",
        required=True,
        help="Path to the input bank statement (.csv or .xlsx).",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Path where the normalized CSV will be written.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the statement reader CLI and return exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    input_path = Path(args.file)
    if not input_path.is_file():
        print(f"Error: Input file not found: {input_path}", file=sys.stderr)
        return 1

    raw_bytes = input_path.read_bytes()
    file_hash = hashlib.sha256(raw_bytes).hexdigest()

    try:
        table = extract_statement_table(raw_bytes, input_path.name)
        statement = process_statement_with_ai(
            table,
            get_default_label_fn(),
            filename=input_path.name,
            file_hash=file_hash,
            max_attempts=3,
        )
    except StatementParseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except StatementProcessingError as exc:
        print(f"Error: {exc.reason}", file=sys.stderr)
        return 1

    output_path = Path(args.out)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(statement.to_csv_text().encode("utf-8"))
    print(
        f"Saved {len(statement.transactions)} rows to {output_path} "
        f"(validated on attempt {statement.attempts_used})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
