"""Data-driven verification of AI column mappings and 3-attempt retry pipeline."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Callable

from .parser import (
    RawStatementTable,
    parse_day_first_date,
    parse_marked_amount,
    parse_plain_number,
)

ALLOWED_LABELS = frozenset(
    {
        "transaction_date",
        "value_date",
        "narration",
        "reference",
        "debit",
        "credit",
        "amount",
        "balance",
        "ignore",
    }
)

UNIQUE_LABELS = ALLOWED_LABELS - {"ignore"}
BALANCE_TOLERANCE = Decimal("0.05")


class MappingValidationError(Exception):
    """Raised when an AI column mapping fails structural or data proofs."""


class StatementProcessingError(Exception):
    """Raised when a statement cannot be validated after max retries."""

    def __init__(self, reason: str, attempts: list[dict[str, object]]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.attempts = attempts


@dataclass(frozen=True, slots=True)
class NormalizedTransaction:
    """Single standardized transaction row in original file order."""

    row_order: int
    txn_date: str
    value_date: str | None
    narration: str
    reference: str | None
    debit: Decimal
    credit: Decimal
    balance: Decimal | None

    def to_csv_row(self) -> list[str]:
        return [
            self.txn_date,
            self.narration,
            f"{self.debit:.2f}",
            f"{self.credit:.2f}",
            f"{self.balance:.2f}" if self.balance is not None else "",
        ]

    def to_dict(self) -> dict[str, object]:
        return {
            "row_order": self.row_order,
            "txn_date": self.txn_date,
            "value_date": self.value_date,
            "narration": self.narration,
            "reference": self.reference,
            "debit": f"{self.debit:.2f}",
            "credit": f"{self.credit:.2f}",
            "balance": f"{self.balance:.2f}" if self.balance is not None else None,
        }


@dataclass(slots=True)
class NormalizedStatement:
    """Fully validated and normalized bank statement ready for export or DB storage."""

    filename: str
    file_hash: str
    content_hash: str
    headers: list[str]
    mapping: dict[str, str]
    attempts_used: int
    attempt_history: list[dict[str, object]] = field(default_factory=list)
    transactions: list[NormalizedTransaction] = field(default_factory=list)
    detected_order: str = "oldest_first"

    def to_csv_text(self) -> str:
        """Render normalized transactions in exact expected_bank_a.csv format."""
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(["txn_date", "narration", "debit", "credit", "balance"])
        for txn in self.transactions:
            writer.writerow(txn.to_csv_row())
        return buf.getvalue()


def _parse_and_check_schema(headers: list[str], reply_text: str) -> dict[str, str]:
    try:
        parsed = json.loads(reply_text)
    except json.JSONDecodeError as exc:
        raise MappingValidationError(
            f"AI reply was not valid JSON ({exc.msg})."
        ) from exc

    if not isinstance(parsed, dict):
        raise MappingValidationError("AI reply must be a JSON object mapping headers to labels.")

    stripped_headers = [h.strip() for h in headers]
    if len(set(stripped_headers)) != len(stripped_headers):
        raise MappingValidationError("Duplicate column headers found in statement table.")

    normalized_reply: dict[str, str] = {}
    for k, v in parsed.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise MappingValidationError("AI reply keys and labels must all be strings.")
        normalized_reply[k.strip()] = v.strip()

    missing = [h for h in stripped_headers if h not in normalized_reply]
    extra = [k for k in normalized_reply if k not in stripped_headers]
    if missing:
        raise MappingValidationError(
            f"AI reply is missing labels for column(s): {', '.join(missing)}."
        )
    if extra:
        raise MappingValidationError(
            f"AI reply included unknown column(s): {', '.join(extra)}."
        )

    ordered_mapping = {h: normalized_reply[h] for h in stripped_headers}

    invalid_labels = sorted({lbl for lbl in ordered_mapping.values() if lbl not in ALLOWED_LABELS})
    if invalid_labels:
        raise MappingValidationError(
            f"AI returned unsupported label(s): {', '.join(invalid_labels)}."
        )

    counts: dict[str, int] = {}
    for lbl in ordered_mapping.values():
        counts[lbl] = counts.get(lbl, 0) + 1

    duplicates = [lbl for lbl in UNIQUE_LABELS if counts.get(lbl, 0) > 1]
    if duplicates:
        raise MappingValidationError(
            f"Label(s) used more than once: {', '.join(sorted(duplicates))}."
        )

    if counts.get("transaction_date", 0) != 1:
        raise MappingValidationError("Exactly one column must be labeled 'transaction_date'.")
    if counts.get("narration", 0) != 1:
        raise MappingValidationError("Exactly one column must be labeled 'narration'.")

    has_amount = counts.get("amount", 0) == 1
    has_debit = counts.get("debit", 0) == 1
    has_credit = counts.get("credit", 0) == 1

    if has_amount and (has_debit or has_credit):
        raise MappingValidationError(
            "Cannot combine 'amount' with 'debit' or 'credit' labels."
        )
    if not has_amount and not (has_debit and has_credit):
        raise MappingValidationError(
            "Statement must map either 'amount' or both 'debit' and 'credit'."
        )

    return ordered_mapping


def _is_monotonic_non_decreasing(dates: list[date]) -> bool:
    return all(dates[i] <= dates[i + 1] for i in range(len(dates) - 1))


def _is_monotonic_non_increasing(dates: list[date]) -> bool:
    return all(dates[i] >= dates[i + 1] for i in range(len(dates) - 1))


def _check_balance_direction(
    debits: list[Decimal],
    credits: list[Decimal],
    balances: list[Decimal],
    direction: str,
) -> tuple[bool, str | None]:
    """Verify running balance equation in 'oldest_first' or 'newest_first' order."""
    n = len(balances)
    if n < 2:
        return True, None

    if direction == "oldest_first":
        for i in range(1, n):
            expected = balances[i - 1] + credits[i] - debits[i]
            if abs(expected - balances[i]) > BALANCE_TOLERANCE:
                return (
                    False,
                    f"row {i + 1}: previous balance {balances[i - 1]:.2f} + credit {credits[i]:.2f} "
                    f"- debit {debits[i]:.2f} = {expected:.2f}, but found {balances[i]:.2f}",
                )
        return True, None

    for i in range(0, n - 1):
        expected = balances[i + 1] + credits[i] - debits[i]
        if abs(expected - balances[i]) > BALANCE_TOLERANCE:
            return (
                False,
                f"row {i + 1}: next (older) balance {balances[i + 1]:.2f} + credit {credits[i]:.2f} "
                f"- debit {debits[i]:.2f} = {expected:.2f}, but found {balances[i]:.2f}",
            )
    return True, None


def validate_and_normalize(
    table: RawStatementTable,
    reply_text: str,
    *,
    filename: str = "",
    file_hash: str = "",
) -> NormalizedStatement:
    """Prove an AI column mapping against actual statement rows and normalize them."""
    mapping = _parse_and_check_schema(table.headers, reply_text)

    stripped_headers = [h.strip() for h in table.headers]
    role_to_idx: dict[str, int] = {}
    ignore_indices: list[int] = []
    for idx, hdr in enumerate(stripped_headers):
        role = mapping[hdr]
        if role == "ignore":
            ignore_indices.append(idx)
        else:
            role_to_idx[role] = idx

    txn_date_idx = role_to_idx["transaction_date"]
    txn_date_header = stripped_headers[txn_date_idx]

    # Identify the contiguous transaction block bounded by valid transaction dates,
    # skipping leading metadata and trailing summary/disclaimer lines.
    date_per_row: list[date | None] = [
        parse_day_first_date(row[txn_date_idx]) for row in table.rows
    ]
    valid_indices = [i for i, dt in enumerate(date_per_row) if dt is not None]
    if not valid_indices:
        raise MappingValidationError(
            f"Column '{txn_date_header}' was labeled 'transaction_date', "
            "but none of its rows contain valid day-first dates."
        )

    first_valid, last_valid = valid_indices[0], valid_indices[-1]
    txn_rows: list[tuple[int, list[str], date]] = []
    for row_idx in range(first_valid, last_valid + 1):
        row = table.rows[row_idx]
        if [c.strip() for c in row] == stripped_headers:
            continue
        dt = date_per_row[row_idx]
        if dt is None:
            # Skip blank spacer lines inside multi-page tables; reject actual broken rows
            if not any(c.strip() for c in row):
                continue
            raise MappingValidationError(
                f"Row {row_idx + 1} inside the statement table has an invalid "
                f"transaction date '{row[txn_date_idx]}'."
            )
        txn_rows.append((row_idx, row, dt))

    if not txn_rows:
        raise MappingValidationError("No valid transaction rows were found.")

    # Validate value_date if mapped and catch transaction_date/value_date swaps
    txn_dates = [dt for _, _, dt in txn_rows]
    val_date_idx = role_to_idx.get("value_date")
    parsed_val_dates: list[date | None] = []
    if val_date_idx is not None:
        val_header = stripped_headers[val_date_idx]
        for pos, (_, row, _) in enumerate(txn_rows):
            raw_val = row[val_date_idx].strip()
            if not raw_val:
                parsed_val_dates.append(None)
                continue
            vdt = parse_day_first_date(raw_val)
            if vdt is None:
                raise MappingValidationError(
                    f"Column '{val_header}' was labeled 'value_date', "
                    f"but row {pos + 1} has invalid date '{raw_val}'."
                )
            parsed_val_dates.append(vdt)

        non_null_vals = [d for d in parsed_val_dates if d is not None]
        txn_mono = _is_monotonic_non_decreasing(txn_dates) or _is_monotonic_non_increasing(txn_dates)
        val_mono = bool(non_null_vals) and (
            _is_monotonic_non_decreasing(non_null_vals) or _is_monotonic_non_increasing(non_null_vals)
        )
        if not txn_mono and val_mono:
            raise MappingValidationError(
                f"'{txn_date_header}' and '{val_header}' appear swapped: "
                f"'{val_header}' is chronologically ordered while '{txn_date_header}' is not."
            )

    # Validate narration (and detect narration/reference swap)
    narr_idx = role_to_idx["narration"]
    narr_header = stripped_headers[narr_idx]
    narrations = [row[narr_idx].strip() for _, row, _ in txn_rows]
    if not any(narrations):
        raise MappingValidationError(
            f"Column '{narr_header}' was labeled 'narration', but it is empty."
        )
    if all(
        parse_day_first_date(n) is not None
        or parse_plain_number(n, allow_negative=True) is not None
        or parse_marked_amount(n) is not None
        for n in narrations
        if n
    ):
        raise MappingValidationError(
            f"Column '{narr_header}' was labeled 'narration', "
            "but every value is a pure number, amount, or date."
        )

    ref_idx = role_to_idx.get("reference")
    references: list[str | None] = []
    if ref_idx is not None:
        references = [row[ref_idx].strip() or None for _, row, _ in txn_rows]
        non_empty_refs = [r for r in references if r]
        if (
            non_empty_refs
            and all(n.isdigit() for n in narrations if n)
            and any(" " in r or "/" in r for r in non_empty_refs)
        ):
            raise MappingValidationError(
                f"'{narr_header}' and '{stripped_headers[ref_idx]}' appear swapped."
            )
    else:
        references = [None] * len(txn_rows)

    # Validate debit/credit OR single marked amount column
    debits: list[Decimal] = []
    credits: list[Decimal] = []

    if "amount" in role_to_idx:
        amt_idx = role_to_idx["amount"]
        amt_header = stripped_headers[amt_idx]
        for pos, (_, row, _) in enumerate(txn_rows):
            raw_amt = row[amt_idx].strip()
            parsed_amt = parse_marked_amount(raw_amt)
            if parsed_amt is None:
                raise MappingValidationError(
                    f"Column '{amt_header}' was labeled 'amount', but row {pos + 1} "
                    f"('{raw_amt}') is not a valid Dr/Cr amount."
                )
            val, direction = parsed_amt
            if direction == "dr":
                debits.append(val)
                credits.append(Decimal("0.00"))
            else:
                debits.append(Decimal("0.00"))
                credits.append(val)
    else:
        dr_idx = role_to_idx["debit"]
        cr_idx = role_to_idx["credit"]
        dr_header = stripped_headers[dr_idx]
        cr_header = stripped_headers[cr_idx]
        for pos, (_, row, _) in enumerate(txn_rows):
            raw_dr = row[dr_idx].strip()
            raw_cr = row[cr_idx].strip()

            if raw_dr:
                dr_val = parse_plain_number(raw_dr, allow_negative=False)
                if dr_val is None:
                    raise MappingValidationError(
                        f"Column '{dr_header}' was labeled 'debit', but row {pos + 1} "
                        f"('{raw_dr}') is not a valid positive number."
                    )
            else:
                dr_val = Decimal("0.00")

            if raw_cr:
                cr_val = parse_plain_number(raw_cr, allow_negative=False)
                if cr_val is None:
                    raise MappingValidationError(
                        f"Column '{cr_header}' was labeled 'credit', but row {pos + 1} "
                        f"('{raw_cr}') is not a valid positive number."
                    )
            else:
                cr_val = Decimal("0.00")

            if dr_val > 0 and cr_val > 0:
                raise MappingValidationError(
                    f"Row {pos + 1} has positive values in both '{dr_header}' and '{cr_header}'."
                )

            debits.append(dr_val)
            credits.append(cr_val)

        if all(d == 0 for d in debits) and all(c == 0 for c in credits):
            raise MappingValidationError(
                f"Both '{dr_header}' and '{cr_header}' are zero across all rows."
            )

    # Validate balance & verify running balance equation
    bal_idx = role_to_idx.get("balance")
    balances: list[Decimal] = []
    detected_order = "oldest_first"

    if bal_idx is not None:
        bal_header = stripped_headers[bal_idx]
        for pos, (_, row, _) in enumerate(txn_rows):
            raw_bal = row[bal_idx].strip()
            bal_val = parse_plain_number(raw_bal, allow_negative=True)
            if bal_val is None:
                raise MappingValidationError(
                    f"Column '{bal_header}' was labeled 'balance', but row {pos + 1} "
                    f"('{raw_bal}') is not a valid number."
                )
            balances.append(bal_val)

        oldest_ok, oldest_err = _check_balance_direction(debits, credits, balances, "oldest_first")
        newest_ok, newest_err = _check_balance_direction(debits, credits, balances, "newest_first")

        can_be_oldest = _is_monotonic_non_decreasing(txn_dates)
        can_be_newest = _is_monotonic_non_increasing(txn_dates)

        if oldest_ok and can_be_oldest:
            detected_order = "oldest_first"
        elif newest_ok and can_be_newest:
            detected_order = "newest_first"
        elif not oldest_ok and not newest_ok:
            raise MappingValidationError(
                f"Running balance check failed ({oldest_err}). "
                "Debit, credit, amount, or balance columns may be mislabeled or swapped."
            )
        else:
            raise MappingValidationError(
                "Balance progression contradicts the chronological order of transaction dates."
            )
    else:
        # Catch if an 'ignore' column was actually the running balance column
        for ign_idx in ignore_indices:
            candidate_bals = [
                parse_plain_number(row[ign_idx], allow_negative=True) for _, row, _ in txn_rows
            ]
            if all(b is not None for b in candidate_bals):
                non_null_bals = [b for b in candidate_bals if b is not None]
                old_ok, _ = _check_balance_direction(debits, credits, non_null_bals, "oldest_first")
                new_ok, _ = _check_balance_direction(debits, credits, non_null_bals, "newest_first")
                if len(non_null_bals) >= 2 and (old_ok or new_ok):
                    raise MappingValidationError(
                        f"Column '{stripped_headers[ign_idx]}' was marked 'ignore', "
                        "but its values match the running account balance."
                    )
        if _is_monotonic_non_increasing(txn_dates) and not _is_monotonic_non_decreasing(txn_dates):
            detected_order = "newest_first"

    normalized_rows: list[NormalizedTransaction] = []
    for pos, (_, _, dt) in enumerate(txn_rows):
        vdt_str = (
            parsed_val_dates[pos].strftime("%Y-%m-%d")
            if val_date_idx is not None and parsed_val_dates[pos] is not None
            else None
        )
        normalized_rows.append(
            NormalizedTransaction(
                row_order=pos,
                txn_date=dt.strftime("%Y-%m-%d"),
                value_date=vdt_str,
                narration=narrations[pos],
                reference=references[pos],
                debit=debits[pos],
                credit=credits[pos],
                balance=balances[pos] if bal_idx is not None else None,
            )
        )

    canonical_payload = json.dumps(
        [t.to_dict() for t in normalized_rows],
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    content_hash = hashlib.sha256(canonical_payload).hexdigest()

    return NormalizedStatement(
        filename=filename,
        file_hash=file_hash,
        content_hash=content_hash,
        headers=table.headers,
        mapping=mapping,
        attempts_used=1,
        transactions=normalized_rows,
        detected_order=detected_order,
    )


def process_statement_with_ai(
    table: RawStatementTable,
    label_fn: Callable[[list[str], list[list[str]], int], str],
    *,
    filename: str = "",
    file_hash: str = "",
    max_attempts: int = 3,
) -> NormalizedStatement:
    """Call ``label_fn`` up to ``max_attempts`` times, proving each reply before trusting it."""
    sample_rows = table.rows[:5]
    attempts_log: list[dict[str, object]] = []

    for attempt in range(1, max_attempts + 1):
        reply_text = label_fn(table.headers, sample_rows, attempt=attempt)
        try:
            statement = validate_and_normalize(
                table,
                reply_text,
                filename=filename,
                file_hash=file_hash,
            )
            attempts_log.append(
                {
                    "attempt": attempt,
                    "status": "passed",
                    "reason": "Column mapping verified against statement data.",
                }
            )
            statement.attempts_used = attempt
            statement.attempt_history = attempts_log
            return statement
        except MappingValidationError as exc:
            attempts_log.append(
                {
                    "attempt": attempt,
                    "status": "rejected",
                    "reason": str(exc),
                }
            )

    last_reason = str(attempts_log[-1]["reason"]) if attempts_log else "Column labeling failed."
    raise StatementProcessingError(
        reason=f"Failed after {max_attempts} attempts. Last reason: {last_reason}",
        attempts=attempts_log,
    )
