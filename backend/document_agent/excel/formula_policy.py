"""Allowlist for functions and references in model-written Excel formulas.

Formulas are written by the model and recalculated by LibreOffice; the user
later opens the file in Excel or LibreOffice. A formula must therefore not
reach the network, local files, other workbooks or system information.
Instead of listing dangerous functions, only known-safe functions are
allowed (owner decision, roadmap 3.7, TD-10); anything else is rejected
with an error the model can act on.

Rules for one formula:

* it must parse as a standard Excel formula (``openpyxl`` tokenizer);
  LibreOffice-only syntax such as ``'file:///x'#$Sheet1.A1`` does not parse
  and is rejected;
* every function must be in ``ALLOWED_FUNCTIONS``; the Excel storage
  prefixes ``_xlfn.`` and ``_xlws.`` are ignored when comparing;
* a reference must point into this workbook: any ``[`` (external
  workbook ``[1]Sheet1!A1``, ``[book.xlsx]``, structured table references)
  or a URL / UNC path is rejected.

Deliberately not allowed (owner decision): ``HYPERLINK`` (puts a clickable
link to a model-chosen address into the file), ``INDIRECT`` (builds a
reference from text at calculation time, so it cannot be checked here),
``INFO`` and ``CELL`` (reveal system details and file paths).
"""

from __future__ import annotations

from typing import Iterable

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import Token, TokenizerError


class FormulaPolicyError(ValueError):
    """A formula uses a function or reference that is not allowed."""


ALLOWED_FUNCTIONS = frozenset({
    # Math and trigonometry
    "ABS", "ACOS", "ASIN", "ATAN", "ATAN2", "CEILING", "CEILING.MATH", "COS",
    "DEGREES", "EVEN", "EXP", "FACT", "FLOOR", "FLOOR.MATH", "GCD", "INT",
    "LCM", "LN", "LOG", "LOG10", "MOD", "MROUND", "ODD", "PI", "POWER",
    "PRODUCT", "QUOTIENT", "RADIANS", "RAND", "RANDBETWEEN", "ROUND",
    "ROUNDDOWN", "ROUNDUP", "SIGN", "SIN", "SQRT", "SUBTOTAL", "AGGREGATE",
    "SUM", "SUMIF", "SUMIFS", "SUMPRODUCT", "SUMSQ", "TAN", "TRUNC",
    # Statistics
    "AVERAGE", "AVERAGEA", "AVERAGEIF", "AVERAGEIFS", "CORREL", "COUNT",
    "COUNTA", "COUNTBLANK", "COUNTIF", "COUNTIFS", "COVARIANCE.P",
    "COVARIANCE.S", "FORECAST", "FORECAST.LINEAR", "GEOMEAN", "GROWTH",
    "HARMEAN", "INTERCEPT", "LARGE", "MAX", "MAXA", "MAXIFS", "MEDIAN", "MIN",
    "MINA", "MINIFS", "MODE", "MODE.SNGL", "NORM.DIST", "NORM.INV",
    "PERCENTILE", "PERCENTILE.EXC", "PERCENTILE.INC", "PERCENTRANK",
    "QUARTILE", "QUARTILE.EXC", "QUARTILE.INC", "RANK", "RANK.AVG", "RANK.EQ",
    "RSQ", "SLOPE", "SMALL", "STDEV", "STDEV.P", "STDEV.S", "STDEVP", "TREND",
    "VAR", "VAR.P", "VAR.S", "VARP",
    # Logical
    "AND", "FALSE", "IF", "IFERROR", "IFNA", "IFS", "NOT", "OR", "SWITCH",
    "TRUE", "XOR",
    # Information about values (not about the system)
    "ISBLANK", "ISERR", "ISERROR", "ISEVEN", "ISFORMULA", "ISLOGICAL", "ISNA",
    "ISNONTEXT", "ISNUMBER", "ISODD", "ISTEXT", "N", "NA",
    # Text
    "CHAR", "CLEAN", "CODE", "CONCAT", "CONCATENATE", "DOLLAR", "EXACT",
    "FIND", "FIXED", "LEFT", "LEN", "LOWER", "MID", "NUMBERVALUE", "PROPER",
    "REPLACE", "REPT", "RIGHT", "SEARCH", "SUBSTITUTE", "T", "TEXT",
    "TEXTJOIN", "TRIM", "UNICHAR", "UNICODE", "UPPER", "VALUE",
    # Date and time
    "DATE", "DATEDIF", "DATEVALUE", "DAY", "DAYS", "DAYS360", "EDATE",
    "EOMONTH", "HOUR", "ISOWEEKNUM", "MINUTE", "MONTH", "NETWORKDAYS",
    "NETWORKDAYS.INTL", "NOW", "SECOND", "TIME", "TIMEVALUE", "TODAY",
    "WEEKDAY", "WEEKNUM", "WORKDAY", "WORKDAY.INTL", "YEAR", "YEARFRAC",
    # Lookup within this workbook
    "CHOOSE", "COLUMN", "COLUMNS", "HLOOKUP", "INDEX", "LOOKUP", "MATCH",
    "OFFSET", "ROW", "ROWS", "TRANSPOSE", "VLOOKUP", "XLOOKUP", "XMATCH",
    # Financial
    "CUMIPMT", "CUMPRINC", "DB", "DDB", "EFFECT", "FV", "IPMT", "IRR", "MIRR",
    "NOMINAL", "NPER", "NPV", "PMT", "PPMT", "PV", "RATE", "SLN", "SYD",
    "XIRR", "XNPV",
})

# Not allowed, with the reason given to the model. Everything else outside
# ALLOWED_FUNCTIONS is rejected with a generic message.
DENIED_REASONS = {
    "WEBSERVICE": "it downloads data from the network",
    "FILTERXML": "it is used to parse downloaded web data",
    "ENCODEURL": "it is used to build web requests",
    "IMAGE": "it downloads an image from the network",
    "STOCKHISTORY": "it downloads data from the network",
    "RTD": "it connects to external programs",
    "DDE": "it connects to external programs",
    "CALL": "it calls code in external libraries",
    "REGISTER.ID": "it calls code in external libraries",
    "HYPERLINK": "it puts a clickable link to an arbitrary address into the file",
    "INDIRECT": "it builds a reference from text, which cannot be checked",
    "INFO": "it reveals information about the computer",
    "CELL": "it can reveal file paths",
}

_STORAGE_PREFIXES = ("_XLFN.", "_XLWS.")
_FORBIDDEN_REFERENCE_MARKERS = ("[", "://", "\\\\", "FILE:")
MAX_REPORTED_PROBLEMS = 20


def _function_name(token_value: str) -> str:
    name = token_value[:-1].strip().upper()  # "SUM(" -> "SUM"
    for prefix in _STORAGE_PREFIXES:
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def formula_problems(formula: str) -> list[str]:
    """Return why ``formula`` is not allowed; an empty list means it is."""

    text = formula if formula.startswith("=") else "=" + formula
    try:
        tokens = Tokenizer(text).items
    except TokenizerError:
        return [
            "it could not be parsed as a standard Excel formula "
            "(use Excel syntax such as =SUM(B5:B9) or ='Other sheet'!B5)"
        ]

    problems: list[str] = []
    for token in tokens:
        if token.type == Token.FUNC and token.subtype == Token.OPEN:
            name = _function_name(token.value)
            if name in ALLOWED_FUNCTIONS:
                continue
            reason = DENIED_REASONS.get(name)
            problems.append(
                f"function {name} is not allowed: {reason}"
                if reason
                else f"function {name} is not in the list of allowed functions"
            )
        elif token.type == Token.OPERAND and token.subtype == Token.RANGE:
            upper = token.value.upper()
            if any(marker in upper for marker in _FORBIDDEN_REFERENCE_MARKERS):
                problems.append(
                    f"reference {token.value} points outside this workbook "
                    "(external workbooks, files, URLs and table references are not allowed)"
                )

    # Report each problem once, in order.
    return list(dict.fromkeys(problems))


def check_formula(formula: str, location: str = "") -> None:
    """Raise ``FormulaPolicyError`` if ``formula`` is not allowed."""

    problems = formula_problems(formula)
    if problems:
        where = f" at {location}" if location else ""
        raise FormulaPolicyError(
            f"Formula {formula!r}{where} is not allowed: {'; '.join(problems)}. "
            "Use common math, statistics, logical, text, date, lookup or financial "
            "functions that refer only to cells in this workbook."
        )


def workbook_formula_problems(cells: Iterable[tuple[str, str]]) -> list[str]:
    """Check ``(location, formula)`` pairs; return up to 20 readable problems."""

    found: list[str] = []
    for location, formula in cells:
        problems = formula_problems(formula)
        if problems:
            found.append(f"{location}: {formula[:200]} ({'; '.join(problems)})")
            if len(found) >= MAX_REPORTED_PROBLEMS:
                break
    return found
