"""Deterministic, unit-checked arithmetic safeguards over validated source excerpts."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Literal

from app.confidence import UNIT_CANON
from app.query_transform import content_tokens


@dataclass
class NumericalInput:
    value: float
    unit: str
    chunk_id: str
    document_id: str
    excerpt: str
    role_tokens: set[str] = field(default_factory=set)


@dataclass
class NumericalComputation:
    status: Literal[
        "computed",
        "not_applicable",
        "missing_inputs",
        "unit_mismatch",
        "ambiguous_inputs",
        "invalid_operation",
    ]
    operation: str | None = None
    inputs: list[NumericalInput] = field(default_factory=list)
    result_value: float | None = None
    unit: str = ""
    formula: str = ""
    formatted_answer: str = ""
    source_chunk_ids: list[str] = field(default_factory=list)


_NUM_WITH_UNIT = re.compile(
    r"(\d+(?:\.\d+)?)\s*(%|percent|dollars|dollar|usd|days|day|weeks|week|months|month|years|year|hours|hour|minutes|minute|seconds|second|attempts|factors|gb)?\b",
    re.I,
)

_DIFF_RE = re.compile(r"\b(remain|remains|remaining|left|difference|net|after\b.*\b(expenditure|spend|spent|cost|deduct))\b", re.I)
_SUM_RE = re.compile(r"\b(combined|sum|altogether|plus)\b|\btotal\b.*\band\b", re.I)
_PCT_RE = re.compile(r"\b(percentage|percent)\b", re.I)
_RATIO_RE = re.compile(r"\b(ratio)\b", re.I)

_SUBTRACTIVE_ROLES = frozenset({"expenditure", "spent", "spend", "expense", "expenses", "cost", "deduction", "used"})
_BASE_ROLES = frozenset({"budget", "allowance", "total", "limit", "allocation", "cap", "income", "revenue"})


def _fmt_num(val: float) -> str:
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.2f}".rstrip("0").rstrip(".")


def detect_numerical_operation(question: str) -> str | None:
    if _PCT_RE.search(question):
        return "percentage"
    if _RATIO_RE.search(question):
        return "ratio"
    if _DIFF_RE.search(question):
        return "difference"
    if _SUM_RE.search(question):
        return "sum"
    return None


def extract_numerical_inputs(selected: list[dict]) -> list[NumericalInput]:
    inputs: list[NumericalInput] = []
    for item in selected:
        cid = str(item.get("chunk_id", ""))
        did = str(item.get("document_id", ""))
        content = item.get("content", "")
        for sent in re.split(r"(?<=[.!?])\s+|\n+", content):
            sent = sent.strip()
            if not sent:
                continue
            role_tokens = set(content_tokens(sent))
            for m in _NUM_WITH_UNIT.finditer(sent):
                num_str, unit_raw = m.group(1), (m.group(2) or "").casefold()
                # Ignore 4-digit calendar years (e.g. 2021, 2025) when unit is empty.
                val = float(num_str)
                if not unit_raw and 1900 <= val <= 2100 and len(num_str) == 4:
                    continue
                unit = UNIT_CANON.get(unit_raw, unit_raw)
                inputs.append(
                    NumericalInput(
                        value=val,
                        unit=unit,
                        chunk_id=cid,
                        document_id=did,
                        excerpt=sent,
                        role_tokens=role_tokens,
                    )
                )
    return inputs


def compute_verified_numerical(question: str, selected: list[dict]) -> NumericalComputation:
    """Perform deterministic, unit-safe arithmetic strictly over validated retrieved excerpts."""
    op = detect_numerical_operation(question)
    if not op:
        return NumericalComputation(status="not_applicable")
    if not selected:
        return NumericalComputation(status="missing_inputs", operation=op)

    all_inputs = extract_numerical_inputs(selected)
    # Require explicit unit-bearing quantities for multi-operand safety when units exist.
    unit_inputs = [inp for inp in all_inputs if inp.unit]
    candidates = unit_inputs if unit_inputs else all_inputs
    if len(candidates) < 2:
        return NumericalComputation(status="missing_inputs", operation=op, inputs=candidates)

    units = {inp.unit for inp in candidates if inp.unit}
    if len(units) > 1:
        return NumericalComputation(status="unit_mismatch", operation=op, inputs=candidates)
    unit = next(iter(units), "")

    if op == "sum":
        total = sum(inp.value for inp in candidates)
        expr = " + ".join(_fmt_num(inp.value) for inp in candidates)
        res_str = f"{_fmt_num(total)} {unit}".strip()
        return NumericalComputation(
            status="computed",
            operation="sum",
            inputs=candidates,
            result_value=total,
            unit=unit,
            formula=f"{expr} = {_fmt_num(total)}",
            formatted_answer=f"Calculated from cited sources ({expr}): {res_str}.",
            source_chunk_ids=list(dict.fromkeys(inp.chunk_id for inp in candidates)),
        )

    if len(candidates) > 2:
        # Filter to operands matching query terms if >2 numbers are present on the page.
        q_toks = set(content_tokens(question))
        relevant_ops = [inp for inp in candidates if inp.role_tokens & q_toks]
        if len(relevant_ops) == 2:
            candidates = relevant_ops
        else:
            return NumericalComputation(status="ambiguous_inputs", operation=op, inputs=candidates)

    a, b = candidates[0], candidates[1]
    if op == "difference":
        # Order base - subtractive using semantic role cues if present; otherwise preserve order.
        if (b.role_tokens & _BASE_ROLES) and (a.role_tokens & _SUBTRACTIVE_ROLES):
            a, b = b, a
        result = a.value - b.value
        expr = f"{_fmt_num(a.value)} - {_fmt_num(b.value)}"
        res_str = f"{_fmt_num(result)} {unit}".strip()
        return NumericalComputation(
            status="computed",
            operation="difference",
            inputs=[a, b],
            result_value=result,
            unit=unit,
            formula=f"{expr} = {_fmt_num(result)}",
            formatted_answer=f"Calculated from cited sources ({expr}): {res_str}.",
            source_chunk_ids=list(dict.fromkeys([a.chunk_id, b.chunk_id])),
        )

    if op == "percentage":
        # If one operand is explicitly marked as base/budget/total, put it in denominator.
        part, whole = (b, a) if (a.role_tokens & _BASE_ROLES) and not (b.role_tokens & _BASE_ROLES) else (a, b)
        if whole.value == 0:
            return NumericalComputation(status="invalid_operation", operation="percentage", inputs=[part, whole])
        pct = (part.value / whole.value) * 100.0
        expr = f"({_fmt_num(part.value)} / {_fmt_num(whole.value)}) * 100"
        return NumericalComputation(
            status="computed",
            operation="percentage",
            inputs=[part, whole],
            result_value=pct,
            unit="%",
            formula=f"{expr} = {_fmt_num(pct)}%",
            formatted_answer=f"Calculated from cited sources ({expr}): {_fmt_num(pct)}%.",
            source_chunk_ids=list(dict.fromkeys([part.chunk_id, whole.chunk_id])),
        )

    if op == "ratio":
        if b.value == 0:
            return NumericalComputation(status="invalid_operation", operation="ratio", inputs=[a, b])
        ratio = a.value / b.value
        expr = f"{_fmt_num(a.value)} / {_fmt_num(b.value)}"
        return NumericalComputation(
            status="computed",
            operation="ratio",
            inputs=[a, b],
            result_value=ratio,
            unit="ratio",
            formula=f"{expr} = {_fmt_num(ratio)}",
            formatted_answer=f"Calculated from cited sources ({expr}): {_fmt_num(ratio)}.",
            source_chunk_ids=list(dict.fromkeys([a.chunk_id, b.chunk_id])),
        )

    return NumericalComputation(status="not_applicable")
