# Task 2: Bank Statement Reader

Reads heterogeneous bank statements (CSV with varying separators or Excel `.xlsx`) into one common normalized table, using a fine-tuned local Ollama model (`statement-mapper`) to propose column labels and verifying every label against the actual file data before trusting or storing it.

## Prerequisites (Local Ollama Model)

This project defaults to the local Ollama model `statement-mapper` at `http://127.0.0.1:11434/api/chat` (`statement_reader/ollama_ai.py`):
- Ensure Ollama is running and the `statement-mapper` model is registered (`ollama list`).
- Optional overrides via environment variables:
  - `OLLAMA_MODEL` (default: `statement-mapper`)
  - `OLLAMA_URL` (default: `http://127.0.0.1:11434/api/chat`)
  - `AI_BACKEND=fake` (switches back to the offline `fake_ai.py` stub if needed)

## Setup

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

## Run the CLI

```bash
python read_statement.py --file data/statements/bank_a.csv --out bank_a_out.csv
```

If all 3 AI attempts fail validation, the CLI prints the plain-English reason to `stderr`, exits with code `1`, and writes no output file.

## Run the Web App

```bash
uvicorn app:app --reload --port 8001
```

Open `http://127.0.0.1:8001` in your browser to:
- Upload one or more `.csv` or `.xlsx` bank statements.
- View each file's status (`Imported`, `Duplicate`, or `Failed`), detected column mapping, and normalized rows in original file order.
- See plain-English failure reasons and per-attempt validation logs if a statement fails all 3 attempts (saving nothing to SQLite).
- Inspect all stored rows across banks in the common database table or download normalized CSVs.

## Run Automated Tests

```bash
pytest -v
```

## Main Design Choices & Why

1. **Zero hardcoded bank or column names (`statement_reader/parser.py`, `statement_reader/validator.py`)**:
   - Delimiters (`,`, `;`, `\t`, `|`) are detected dynamically by scoring consistent column widths across sample lines.
   - Header rows are located generically by finding the row with distinct non-numeric/non-date labels supported by rows of matching width containing dates and amounts below it.
   - Trailing footer/summary lines (`Closing balance`, disclaimers) and leading title/account lines are stripped using the validated `transaction_date` span while keeping the exact transaction order (`oldest_first` or `newest_first`).
2. **Data-driven proof of AI mappings (`validate_and_normalize`)**:
   - Schema checks enforce allowed labels, single `transaction_date`/`narration`, and mutually exclusive `debit`+`credit` vs `amount` (`Dr`/`Cr`).
   - Value checks prove day-first dates, Indian/Western comma-grouped numbers, `Dr`/`Cr` tags on `amount`, and `transaction_date`/`value_date` swap detection via chronological monotonicity.
   - Running balance math (`prev_bal + credit - debit == curr_bal`, checked in oldest-first or newest-first direction consistent with dates) catches subtle mistakes such as swapped `debit`/`credit` or an ignored balance column.
   - Up to 3 attempts (`attempt=1, 2, 3`) are tried against the active column-labeling backend (`statement_reader/ollama_ai.py` using fine-tuned `statement-mapper` with JSON Schema `format` constraints by default, or `fake_ai.label_columns` when `AI_BACKEND=fake`); after 3 failures, nothing is saved.
3. **Byte-level & normalized-content deduplication (`statement_reader/db.py`)**:
   - SQLite stores both `file_hash` (SHA-256 of raw file bytes) and `content_hash` (SHA-256 of normalized ordered rows). Re-uploading the same statement under a new filename or re-exported line endings will never store duplicate rows.

## Known Limitations & What Could Break

- **Local Ollama dependency by default**: Unless `AI_BACKEND=fake` is set, Ollama must be running locally with the `statement-mapper` model registered (`ollama list`).

- **Legacy `.xls` files**: `openpyxl` supports `.xlsx`/`.xlsm` natively; binary `.xls` files are rejected with a clear message asking for `.xlsx` or `.csv`.
- **Statements with inconsistent running balances**: If an unseen bank includes mid-statement rounding adjustments larger than `0.05` or omits running balances while having non-monotonic transaction dates, the balance consistency guard will reject the mapping.
- **Repeated mid-table non-transaction notes**: Completely blank spacer rows and repeated column headers inside multi-page tables are skipped cleanly, while corrupted rows inside the active date span fail validation intentionally so silent data loss does not occur.
