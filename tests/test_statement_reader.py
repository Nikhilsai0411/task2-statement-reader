"""Comprehensive automated tests for Task 2: Bank Statement Reader."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import create_app
from fake_ai import label_columns
from read_statement import main as cli_main
from statement_reader.parser import extract_statement_table
from statement_reader.validator import (
    MappingValidationError,
    StatementProcessingError,
    process_statement_with_ai,
    validate_and_normalize,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BANK_A_CSV = PROJECT_ROOT / "data" / "statements" / "bank_a.csv"
BANK_B_CSV = PROJECT_ROOT / "data" / "statements" / "bank_b.csv"
BANK_C_XLSX = PROJECT_ROOT / "data" / "statements" / "bank_c.xlsx"
EXPECTED_BANK_A = PROJECT_ROOT / "data" / "expected_bank_a.csv"


def test_bank_a_cli_matches_expected_exact(tmp_path: Path) -> None:
    out_csv = tmp_path / "bank_a_out.csv"
    rc = cli_main(["--file", str(BANK_A_CSV), "--out", str(out_csv)])
    assert rc == 0
    assert out_csv.read_bytes() == EXPECTED_BANK_A.read_bytes()


def test_all_three_sample_statements_succeed() -> None:
    # Bank A: attempt 1, 30 rows
    raw_a = BANK_A_CSV.read_bytes()
    stmt_a = process_statement_with_ai(
        extract_statement_table(raw_a, "bank_a.csv"),
        label_columns,
        filename="bank_a.csv",
        file_hash=hashlib.sha256(raw_a).hexdigest(),
    )
    assert stmt_a.attempts_used == 1
    assert len(stmt_a.transactions) == 30
    assert stmt_a.to_csv_text().encode("utf-8") == EXPECTED_BANK_A.read_bytes()

    # Bank B: attempt 1 truncated JSON rejected, attempt 2 succeeds, 25 rows
    raw_b = BANK_B_CSV.read_bytes()
    stmt_b = process_statement_with_ai(
        extract_statement_table(raw_b, "bank_b.csv"),
        label_columns,
        filename="bank_b.csv",
        file_hash=hashlib.sha256(raw_b).hexdigest(),
    )
    assert stmt_b.attempts_used == 2
    assert len(stmt_b.transactions) == 25
    assert stmt_b.transactions[0].credit.as_tuple() and str(stmt_b.transactions[0].credit) == "7732.68"
    assert str(stmt_b.transactions[0].balance) == "147732.68"

    # Bank C: attempt 1 mislabels Details as amount, attempt 2 succeeds, 28 rows
    raw_c = BANK_C_XLSX.read_bytes()
    stmt_c = process_statement_with_ai(
        extract_statement_table(raw_c, "bank_c.xlsx"),
        label_columns,
        filename="bank_c.xlsx",
        file_hash=hashlib.sha256(raw_c).hexdigest(),
    )
    assert stmt_c.attempts_used == 2
    assert len(stmt_c.transactions) == 28
    # Row 12 (index 11) in bank_c.xlsx had float noise 85725.25999999999
    assert str(stmt_c.transactions[11].balance) == "85725.26"


def test_unseen_bank_semicolon_newest_first_preserves_order() -> None:
    unseen_csv = (
        "Unseen Regional Bank Statement\n"
        "Account;998877\n"
        "\n"
        "Posted;Description;Outflow;Inflow;RunningBal\n"
        "15.05.2025;SALARY;0.00;50,000.00;1,48,500.00\n"
        "14.05.2025;RENT;1,500.00;0.00;98,500.00\n"
        "10.05.2025;OPENING DEPOSIT;0.00;1,00,000.00;1,00,000.00\n"
        "Footer summary line\n"
    ).encode("utf-8")

    def fake_unseen_ai(headers, sample_rows, attempt=1):
        return json.dumps(
            {
                "Posted": "transaction_date",
                "Description": "narration",
                "Outflow": "debit",
                "Inflow": "credit",
                "RunningBal": "balance",
            }
        )

    table = extract_statement_table(unseen_csv, "unseen.csv")
    assert table.separator == ";"
    stmt = process_statement_with_ai(table, fake_unseen_ai, filename="unseen.csv")
    assert stmt.detected_order == "newest_first"
    # Original newest-first order preserved
    assert [t.txn_date for t in stmt.transactions] == [
        "2025-05-15",
        "2025-05-14",
        "2025-05-10",
    ]


def test_catches_subtle_swapped_debit_credit_and_retries() -> None:
    raw_a = BANK_A_CSV.read_bytes()
    table = extract_statement_table(raw_a, "bank_a.csv")

    swapped_reply = json.dumps(
        {
            "Txn Date": "transaction_date",
            "Narration": "narration",
            "Withdrawal": "credit",  # swapped!
            "Deposit": "debit",      # swapped!
            "Closing Balance": "balance",
        }
    )
    with pytest.raises(MappingValidationError, match="Running balance check failed"):
        validate_and_normalize(table, swapped_reply)

    def ai_recovers(headers, sample_rows, attempt=1):
        if attempt == 1:
            return swapped_reply
        return label_columns(headers, sample_rows, attempt=1)

    stmt = process_statement_with_ai(table, ai_recovers)
    assert stmt.attempts_used == 2


def test_catches_swapped_txn_and_value_dates() -> None:
    raw_c = BANK_C_XLSX.read_bytes()
    table = extract_statement_table(raw_c, "bank_c.xlsx")
    # In bank_c.xlsx, Tran Dt is monotonic while Val Dt is non-monotonic
    swapped_dates = json.dumps(
        {
            "Tran Dt": "value_date",
            "Val Dt": "transaction_date",
            "Details": "narration",
            "Ref": "reference",
            "Dr Amt": "debit",
            "Cr Amt": "credit",
            "Bal": "balance",
        }
    )
    with pytest.raises(MappingValidationError, match="appear swapped"):
        validate_and_normalize(table, swapped_dates)


def test_catches_ignored_balance_column() -> None:
    raw_a = BANK_A_CSV.read_bytes()
    table = extract_statement_table(raw_a, "bank_a.csv")
    ignored_bal = json.dumps(
        {
            "Txn Date": "transaction_date",
            "Narration": "narration",
            "Withdrawal": "debit",
            "Deposit": "credit",
            "Closing Balance": "ignore",
        }
    )
    with pytest.raises(MappingValidationError, match="running account balance"):
        validate_and_normalize(table, ignored_bal)


def test_three_failures_stop_and_save_nothing(tmp_path: Path) -> None:
    bad_csv = (
        "ColA,ColB,ColC,ColD,ColE\n"
        "01/04/2025,ITEM,100.00,0.00,1000.00\n"
        "02/04/2025,ITEM2,50.00,0.00,950.00\n"
    ).encode("utf-8")

    def always_wrong_ai(headers, sample_rows, attempt=1):
        return json.dumps(
            {
                "ColA": "transaction_date",
                "ColB": "narration",
                "ColC": "credit",  # wrong polarity -> fails balance math
                "ColD": "debit",
                "ColE": "balance",
            }
        )

    db_path = tmp_path / "test.db"
    application = create_app(db_path=db_path, label_fn=always_wrong_ai)

    with TestClient(application) as client:
        resp = client.post(
            "/api/statements/upload",
            files={"file": ("broken.csv", bad_csv, "text/csv")},
        )
        assert resp.status_code == 422
        body = resp.json()
        assert body["status"] == "failed"
        assert "Nothing was saved" in body["reason"]
        assert len(body["attempts"]) == 3

        # Confirm 0 statements and 0 rows were saved
        assert client.get("/api/statements").json()["total_rows_stored"] == 0
        assert client.get("/api/rows").json()["count"] == 0


def test_fastapi_upload_deduplication_even_with_new_filename(tmp_path: Path) -> None:
    db_path = tmp_path / "statements.db"
    application = create_app(db_path=db_path, label_fn=label_columns)

    with TestClient(application) as client:
        # Offline HTML and local assets check
        home = client.get("/")
        assert home.status_code == 200
        assert 'src="http' not in home.text and 'href="http' not in home.text
        assert client.get("/static/styles.css").status_code == 200
        assert client.get("/static/app.js").status_code == 200

        # Upload all 3 sample statements
        r_a = client.post(
            "/api/statements/upload",
            files={"file": ("bank_a.csv", BANK_A_CSV.read_bytes(), "text/csv")},
        )
        assert r_a.status_code == 200
        assert r_a.json()["status"] == "success"
        stmt_a_id = r_a.json()["statement_id"]

        r_b = client.post(
            "/api/statements/upload",
            files={"file": ("bank_b.csv", BANK_B_CSV.read_bytes(), "text/csv")},
        )
        assert r_b.status_code == 200
        assert r_b.json()["status"] == "success"

        r_c = client.post(
            "/api/statements/upload",
            files={
                "file": (
                    "bank_c.xlsx",
                    BANK_C_XLSX.read_bytes(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        assert r_c.status_code == 200
        assert r_c.json()["status"] == "success"

        assert client.get("/api/rows").json()["count"] == 30 + 25 + 28

        # Re-upload bank_a with a new filename -> must NOT store rows twice
        r_dup_name = client.post(
            "/api/statements/upload",
            files={"file": ("bank_a_renamed.csv", BANK_A_CSV.read_bytes(), "text/csv")},
        )
        assert r_dup_name.status_code == 200
        assert r_dup_name.json()["status"] == "duplicate"
        assert r_dup_name.json()["existing_filename"] == "bank_a.csv"
        assert client.get("/api/rows").json()["count"] == 83

        # Re-upload bank_a with LF-only line endings & another name -> content_hash catches it
        lf_bytes = BANK_A_CSV.read_bytes().replace(b"\r\n", b"\n")
        r_dup_content = client.post(
            "/api/statements/upload",
            files={"file": ("bank_a_reexported.csv", lf_bytes, "text/csv")},
        )
        assert r_dup_content.status_code == 200
        assert r_dup_content.json()["status"] == "duplicate"
        assert client.get("/api/rows").json()["count"] == 83

        # Export normalized CSV for bank_a matches expected_bank_a.csv
        csv_dl = client.get(f"/api/statements/{stmt_a_id}/csv")
        assert csv_dl.status_code == 200
        assert csv_dl.content == EXPECTED_BANK_A.read_bytes()


def test_ollama_adapter_schema_and_error_handling(monkeypatch) -> None:
    import httpx
    from statement_reader import ollama_ai

    captured: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "Date": "transaction_date",
                            "Memo": "narration",
                            "Out": "debit",
                            "In": "credit",
                            "Bal": "balance",
                        }
                    )
                }
            }

    def fake_post(url: str, json: dict[str, object], timeout: float) -> FakeResponse:
        captured["url"] = url
        captured["payload"] = json
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)
    reply = ollama_ai.label_columns(
        ["Date", "Memo", "Out", "In", "Bal"],
        [["01/04/2025", "SALARY", "", "1000.00", "1000.00"]],
        attempt=1,
    )
    assert json.loads(reply)["Date"] == "transaction_date"
    payload = captured["payload"]
    assert payload["model"] == "statement-mapper"
    assert payload["format"]["required"] == ["Date", "Memo", "Out", "In", "Bal"]
    assert payload["options"]["temperature"] == 0.0

    def failing_post(*args, **kwargs):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(httpx, "post", failing_post)
    err_reply = ollama_ai.label_columns(["Date"], [["01/04/2025"]], attempt=1)
    assert "Could not reach Ollama" in err_reply
