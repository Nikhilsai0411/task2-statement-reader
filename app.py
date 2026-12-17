"""FastAPI web server and REST API for Task 2: Bank Statement Reader."""

from __future__ import annotations

import csv
import hashlib
import io
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from statement_reader.db import (
    find_duplicate_statement,
    get_statement_with_rows,
    init_db,
    list_all_rows,
    list_statements,
    save_statement,
)
from statement_reader.ollama_ai import get_default_label_fn
from statement_reader.parser import StatementParseError, extract_statement_table
from statement_reader.validator import (
    StatementProcessingError,
    process_statement_with_ai,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_DB_PATH = Path(os.environ.get("STATEMENTS_DB_PATH", str(BASE_DIR / "statements.db")))


def create_app(
    db_path: Path | str = DEFAULT_DB_PATH,
    label_fn: Callable[[list[str], list[list[str]], int], str] | None = None,
) -> FastAPI:
    """Application factory allowing tests to inject isolated DBs and AI functions."""
    resolved_db = Path(db_path)
    active_label_fn = label_fn if label_fn is not None else get_default_label_fn()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(resolved_db)
        yield

    application = FastAPI(
        title="Bank Statement Reader",
        description="Read heterogeneous bank statements into a common validated table.",
        lifespan=lifespan,
    )

    if STATIC_DIR.is_dir():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(str(STATIC_DIR / "index.html"))

    @application.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/api/statements")
    async def get_statements() -> dict[str, object]:
        statements = list_statements(resolved_db)
        all_rows = list_all_rows(resolved_db)
        return {
            "statements": statements,
            "total_rows_stored": len(all_rows),
        }

    @application.get("/api/rows")
    async def get_all_rows() -> dict[str, object]:
        rows = list_all_rows(resolved_db)
        return {"rows": rows, "count": len(rows)}

    @application.get("/api/statements/{statement_id}")
    async def get_statement(statement_id: int) -> dict[str, object]:
        data = get_statement_with_rows(resolved_db, statement_id)
        if data is None:
            raise HTTPException(status_code=404, detail=f"Statement #{statement_id} not found.")
        return data

    @application.get("/api/statements/{statement_id}/csv")
    async def download_statement_csv(statement_id: int) -> PlainTextResponse:
        data = get_statement_with_rows(resolved_db, statement_id)
        if data is None:
            raise HTTPException(status_code=404, detail=f"Statement #{statement_id} not found.")

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(["txn_date", "narration", "debit", "credit", "balance"])
        for row in data["rows"]:
            writer.writerow(
                [
                    row["txn_date"],
                    row["narration"],
                    row["debit"],
                    row["credit"],
                    row["balance"] if row["balance"] is not None else "",
                ]
            )
        stem = Path(str(data["filename"])).stem
        return PlainTextResponse(
            content=buf.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{stem}_normalized.csv"'},
        )

    @application.post("/api/statements/upload")
    async def upload_statement(file: UploadFile = File(...)) -> JSONResponse:
        filename = file.filename or "statement"
        raw_bytes = await file.read()
        if not raw_bytes:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "failed",
                    "filename": filename,
                    "reason": "Uploaded file is empty. Nothing was saved.",
                    "attempts": [],
                    "rows": [],
                },
            )

        file_hash = hashlib.sha256(raw_bytes).hexdigest()

        # Fast check for identical file bytes before invoking parsing/AI
        exact_dup = find_duplicate_statement(resolved_db, file_hash=file_hash)
        if exact_dup is not None:
            existing = get_statement_with_rows(resolved_db, int(exact_dup["id"]))
            return JSONResponse(
                status_code=200,
                content={
                    "status": "duplicate",
                    "filename": filename,
                    "statement_id": int(exact_dup["id"]),
                    "existing_filename": exact_dup["filename"],
                    "reason": (
                        f"This statement is identical to '{exact_dup['filename']}' "
                        "(already imported). Duplicate rows were not stored."
                    ),
                    "row_count": exact_dup["row_count"],
                    "mapping": existing["mapping"] if existing else {},
                    "rows": existing["rows"] if existing else [],
                },
            )

        try:
            table = extract_statement_table(raw_bytes, filename)
            normalized = process_statement_with_ai(
                table,
                active_label_fn,
                filename=filename,
                file_hash=file_hash,
                max_attempts=3,
            )
        except StatementParseError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "failed",
                    "filename": filename,
                    "reason": f"{exc} Nothing was saved from this file.",
                    "attempts": [],
                    "rows": [],
                },
            )
        except StatementProcessingError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "failed",
                    "filename": filename,
                    "reason": f"{exc.reason} Nothing was saved from this file.",
                    "attempts": exc.attempts,
                    "rows": [],
                },
            )

        statement_id, is_duplicate, existing_meta = save_statement(resolved_db, normalized)
        stored = get_statement_with_rows(resolved_db, statement_id)

        if is_duplicate and existing_meta is not None:
            return JSONResponse(
                status_code=200,
                content={
                    "status": "duplicate",
                    "filename": filename,
                    "statement_id": statement_id,
                    "existing_filename": existing_meta["filename"],
                    "reason": (
                        f"This statement has the exact same transactions as '{existing_meta['filename']}' "
                        "(already imported). Duplicate rows were not stored."
                    ),
                    "row_count": existing_meta["row_count"],
                    "mapping": stored["mapping"] if stored else normalized.mapping,
                    "rows": stored["rows"] if stored else [],
                },
            )

        return JSONResponse(
            status_code=200,
            content={
                "status": "success",
                "filename": filename,
                "statement_id": statement_id,
                "attempts_used": normalized.attempts_used,
                "attempts": normalized.attempt_history,
                "detected_order": normalized.detected_order,
                "row_count": len(normalized.transactions),
                "mapping": normalized.mapping,
                "rows": stored["rows"] if stored else [],
            },
        )

    return application


app = create_app()
