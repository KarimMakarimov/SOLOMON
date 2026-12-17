"""Structural, formula and LibreOffice recalculation checks for .xlsx files."""

from __future__ import annotations

from pathlib import Path
from typing import Any
import functools
import logging
import shutil
import subprocess
import tempfile
import zipfile
import sys
import uuid

from openpyxl import load_workbook

from .formula_checks import analyse_formulas
from .formula_policy import workbook_formula_problems
from security import audit

logger = logging.getLogger("solomon.excel")

UNSHARE_ARGS = ("--user", "--map-current-user", "--net")


def _formula_text(value: Any) -> str | None:
    """Formula text of an openpyxl cell value (plain or array formula), else None."""

    if isinstance(value, str):
        return value if value.startswith("=") else None
    text = getattr(value, "text", None)  # openpyxl ArrayFormula
    return text if isinstance(text, str) else None


@functools.lru_cache(maxsize=1)
def network_isolation_prefix() -> tuple[str, ...]:
    """Command prefix that runs a program without network access, or ``()``.

    ``unshare --user --map-current-user --net`` gives LibreOffice an empty
    network namespace (no interfaces but a down loopback) while keeping the
    user id, so the UNO pipe in /tmp still matches. Needs unprivileged user
    namespaces; when they are unavailable the result is empty and
    recalculation runs with network access (logged and audited).
    """

    unshare = shutil.which("unshare")
    if not unshare:
        return ()
    try:
        probe = subprocess.run(
            [unshare, *UNSHARE_ARGS, "true"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    return (unshare, *UNSHARE_ARGS, "--") if probe.returncode == 0 else ()

ERROR_TOKENS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!")


def _find_uno_python() -> str | None:
    """Find a Python interpreter with the system LibreOffice UNO bridge."""
    candidates = ["/usr/bin/python3", shutil.which("python3"), sys.executable]
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen or not Path(candidate).exists():
            continue
        seen.add(candidate)
        try:
            probe = subprocess.run(
                [candidate, "-c", "import uno"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if probe.returncode == 0:
                return candidate
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def recalculate_with_libreoffice(path: str | Path, timeout_seconds: int = 120) -> dict[str, Any]:
    """Recalculate an XLSX through LibreOffice UNO and safely replace it.

    A temporary copy is opened by a dedicated headless LibreOffice process.
    ``calculateAll()`` is called explicitly, then the document is saved. The
    original workbook is replaced only after the recalculated copy is readable
    and its formula count is unchanged.
    """
    target = Path(path).expanduser().resolve()
    executable = shutil.which("libreoffice") or shutil.which("soffice")
    if not executable:
        return {"status": "unavailable", "message": "LibreOffice was not found on PATH."}
    uno_python = _find_uno_python()
    if not uno_python:
        return {
            "status": "unavailable",
            "message": "The Python UNO bridge is missing. Install it with: sudo apt install python3-uno",
        }
    if not target.is_file() or target.suffix.lower() != ".xlsx":
        return {"status": "failed", "message": "Expected an existing .xlsx file."}

    try:
        source_wb = load_workbook(target, data_only=False, read_only=True)
        source_formulas = [
            (f"{ws.title}!{cell.coordinate}", text)
            for ws in source_wb.worksheets
            for row in ws.iter_rows()
            for cell in row
            if hasattr(cell, "coordinate")
            for text in [_formula_text(cell.value)]
            if text is not None
        ]
        source_wb.close()
    except Exception as exc:
        return {"status": "failed", "message": f"Original workbook could not be inspected: {exc}"}
    source_formula_count = len(source_formulas)

    # Never let LibreOffice evaluate a formula outside the allowlist (3.7).
    disallowed = workbook_formula_problems(source_formulas)
    if disallowed:
        return {
            "status": "failed",
            "message": "Workbook contains formulas that are not allowed; it was not recalculated.",
            "disallowed_formulas": disallowed,
        }

    isolation = network_isolation_prefix()
    if not isolation:
        logger.warning("Recalculating %s with network access: unshare is unavailable.", target.name)
        audit.record("excel_recalc_without_network_isolation", file=target.name)

    uno_client = '''import sys
import time
import uno
from com.sun.star.beans import PropertyValue

file_path, pipe_name = sys.argv[1], sys.argv[2]
local_context = uno.getComponentContext()
resolver = local_context.ServiceManager.createInstanceWithContext(
    "com.sun.star.bridge.UnoUrlResolver", local_context
)
remote_context = None
for _ in range(150):
    try:
        remote_context = resolver.resolve(
            f"uno:pipe,name={pipe_name};urp;StarOffice.ComponentContext"
        )
        break
    except Exception:
        time.sleep(0.1)
if remote_context is None:
    raise RuntimeError("Could not connect to the LibreOffice UNO listener")

desktop = remote_context.ServiceManager.createInstanceWithContext(
    "com.sun.star.frame.Desktop", remote_context
)
hidden = PropertyValue()
hidden.Name = "Hidden"
hidden.Value = True
read_only = PropertyValue()
read_only.Name = "ReadOnly"
read_only.Value = False
url = uno.systemPathToFileUrl(file_path)
document = desktop.loadComponentFromURL(url, "_blank", 0, (hidden, read_only))
if document is None:
    raise RuntimeError("LibreOffice could not open the workbook")
try:
    document.enableAutomaticCalculation(True)
    document.calculateAll()
    document.store()
finally:
    document.close(True)
print("RECALCULATED")
'''

    with tempfile.TemporaryDirectory(prefix="solomon_lo_uno_") as temp_dir:
        temp_root = Path(temp_dir)
        working_copy = temp_root / target.name
        profile_dir = temp_root / "lo_profile"
        script_path = temp_root / "recalculate.py"
        shutil.copy2(target, working_copy)
        profile_dir.mkdir()
        script_path.write_text(uno_client, encoding="utf-8")
        pipe_name = f"solomon_{uuid.uuid4().hex}"
        command = [
            *isolation,
            executable,
            "--headless",
            "--nologo",
            "--nodefault",
            "--norestore",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile_dir.as_uri()}",
            f"--accept=pipe,name={pipe_name};urp;StarOffice.ServiceManager",
        ]

        try:
            lo_process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return {"status": "failed", "message": f"Could not start LibreOffice: {exc}"}

        try:
            result = subprocess.run(
                [uno_python, str(script_path), str(working_copy), pipe_name],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"status": "failed", "message": f"LibreOffice recalculation timed out after {timeout_seconds} seconds."}
        except OSError as exc:
            return {"status": "failed", "message": f"Could not run the UNO client: {exc}"}
        finally:
            lo_process.terminate()
            try:
                lo_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                lo_process.kill()
                lo_process.wait(timeout=5)

        if result.returncode != 0 or "RECALCULATED" not in result.stdout:
            detail = (result.stderr or result.stdout).strip()
            return {
                "status": "failed",
                "message": "LibreOffice UNO could not recalculate the workbook.",
                "details": detail[-2000:],
            }

        try:
            check_wb = load_workbook(working_copy, data_only=False, read_only=True)
            recalculated_formula_count = sum(
                1
                for ws in check_wb.worksheets
                for row in ws.iter_rows()
                for cell in row
                if isinstance(cell.value, str) and cell.value.startswith("=")
            )
            check_wb.close()
            if recalculated_formula_count != source_formula_count:
                return {
                    "status": "failed",
                    "message": "Formula count changed during recalculation; original file was preserved.",
                    "formula_count_before": source_formula_count,
                    "formula_count_after": recalculated_formula_count,
                }

            values_wb = load_workbook(working_copy, data_only=True, read_only=True)
            calculated_error_cells = []
            for ws in values_wb.worksheets:
                for row in ws.iter_rows():
                    for cell in row:
                        if isinstance(cell.value, str) and cell.value in ERROR_TOKENS:
                            calculated_error_cells.append(f"{ws.title}!{cell.coordinate}: {cell.value}")
            values_wb.close()
            if calculated_error_cells:
                return {
                    "status": "failed",
                    "message": "Calculated workbook contains formula errors; original file was preserved.",
                    "error_cells": calculated_error_cells[:50],
                }
            shutil.copy2(working_copy, target)
        except Exception as exc:
            return {"status": "failed", "message": f"Could not safely finalize recalculated workbook: {exc}"}

    return {
        "status": "recalculated",
        "path": str(target),
        "network_isolated": bool(isolation),
        "formula_count": source_formula_count,
        "engine": "LibreOffice Calc via UNO",
        "message": "Formulas were explicitly recalculated and the updated workbook replaced the original.",
    }


def validate_workbook(
    path: str | Path,
    expected_sheets: list[str] | None = None,
    minimum_formula_count: int = 0,
    recalculate: bool = False,
    layouts: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check XLSX integrity, sheet structure and formulas.

    Set ``recalculate=True`` to recalculate using LibreOffice before the final
    inspection. Without that option this function performs structural checks
    only and clearly reports that formula results were not recalculated.

    Formula semantics are always checked (see ``formula_checks``): aggregates
    over title/header rows or over cells without numbers fail validation, and
    every formula's value is returned in ``formula_cells``. ``layouts`` maps
    sheet names to the Excel engine's sheet layout and enables the
    header-row check.
    """
    target = Path(path).expanduser().resolve()
    errors: list[str] = []
    warnings: list[str] = []
    recalculation: dict[str, Any] | None = None

    if not target.is_file():
        return {"status": "failed", "path": str(target), "errors": ["File does not exist."], "warnings": []}
    if target.suffix.lower() != ".xlsx":
        errors.append("File extension is not .xlsx.")

    if recalculate:
        recalculation = recalculate_with_libreoffice(target)
        if recalculation.get("status") != "recalculated":
            errors.append(str(recalculation.get("message", "LibreOffice recalculation failed.")))

    try:
        with zipfile.ZipFile(target, "r") as archive:
            bad_member = archive.testzip()
            if bad_member:
                errors.append(f"Corrupt XLSX package member: {bad_member}")
    except (zipfile.BadZipFile, OSError) as exc:
        return {"status": "failed", "path": str(target), "errors": [f"Invalid XLSX container: {exc}"], "warnings": []}

    try:
        workbook = load_workbook(target, data_only=False, read_only=False)
        values_workbook = load_workbook(target, data_only=True)
    except Exception as exc:
        return {"status": "failed", "path": str(target), "errors": [f"Could not open workbook: {exc}"], "warnings": []}

    sheet_names = workbook.sheetnames
    if not sheet_names:
        errors.append("Workbook contains no worksheets.")
    missing = sorted(set(expected_sheets or []) - set(sheet_names))
    if missing:
        errors.append(f"Missing expected worksheets: {', '.join(missing)}")

    formula_count = 0
    nonempty_cells = 0
    error_cells: list[str] = []
    formulas: list[tuple[str, str]] = []
    for worksheet in workbook.worksheets:
        if worksheet.max_row < 1 or worksheet.max_column < 1:
            warnings.append(f"Worksheet {worksheet.title!r} appears empty.")
        values_ws = values_workbook[worksheet.title] if recalculate else None
        for row in worksheet.iter_rows():
            for cell in row:
                value = cell.value
                if value is None:
                    continue
                nonempty_cells += 1
                formula_text = _formula_text(value)
                if formula_text is not None:
                    formulas.append((f"{worksheet.title}!{cell.coordinate}", formula_text))
                is_formula = isinstance(value, str) and value.startswith("=")
                if is_formula:
                    formula_count += 1
                    if any(token in value for token in ERROR_TOKENS):
                        error_cells.append(f"{worksheet.title}!{cell.coordinate} contains an error token in its formula")
                    if values_ws is not None:
                        calculated_value = values_ws[cell.coordinate].value
                        if isinstance(calculated_value, str) and calculated_value in ERROR_TOKENS:
                            error_cells.append(f"{worksheet.title}!{cell.coordinate} calculated to {calculated_value}")
                elif isinstance(value, str) and value in ERROR_TOKENS:
                    error_cells.append(f"{worksheet.title}!{cell.coordinate} contains {value}")

    errors.extend(
        f"Formula not allowed: {problem}" for problem in workbook_formula_problems(formulas)
    )
    formula_analysis = analyse_formulas(workbook, values_workbook, layouts)
    errors.extend(f"Formula check: {issue}" for issue in formula_analysis["issues"])
    warnings.extend(f"Formula placement: {item}" for item in formula_analysis["warnings"])

    if formula_count < minimum_formula_count:
        errors.append(f"Expected at least {minimum_formula_count} formulas, found {formula_count}.")
    errors.extend(error_cells)
    if formula_count and not recalculate:
        warnings.append("Formula syntax was inspected, but calculated results have not been independently recalculated.")

    libreoffice = shutil.which("libreoffice") or shutil.which("soffice")
    workbook.close()
    if values_workbook:
        values_workbook.close()

    result = {
        "status": "passed" if not errors else "failed",
        "path": str(target),
        "filename": target.name,
        "size_bytes": target.stat().st_size,
        "sheet_names": sheet_names,
        "sheet_count": len(sheet_names),
        "nonempty_cells": nonempty_cells,
        "formula_count": formula_count,
        "libreoffice_available": bool(libreoffice),
        "errors": errors,
        "warnings": warnings,
        "formula_cells": formula_analysis["formula_cells"],
        "formula_cells_truncated": formula_analysis["formula_cells_truncated"],
        "formula_values_source": (
            "recalculated by LibreOffice"
            if recalculation is not None and recalculation.get("status") == "recalculated"
            else "cached values written at creation (not recalculated)"
        ),
    }
    if recalculation is not None:
        result["recalculation"] = recalculation
    return result
