"""Deterministic Error Validation & Targeted 15-Class Recovery Path Builders."""
import ast
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from app.agents.master.context import ErrorRecord, ExecutionRecord, ValidationRecord
from app.agents.recovery.schemas import RecoveryStep
from app.observation.classifier import ErrorClassifier
from app.schemas.enums import ErrorType, NetworkPolicy
from app.security.policy import SecurityPolicyEngine


# ---------------------------------------------------------------------------
# 15-Class Error Taxonomy Targeted Fix-Plan Playbook
# ---------------------------------------------------------------------------

REMEDIATION_PLAYBOOK: Dict[ErrorType, Dict[str, Any]] = {
    ErrorType.SYNTAX_ERROR: {
        "strategy_tag": "ast_syntax_correction",
        "primary": (
            "Locate the exact syntax failure line via AST/traceback and apply minimal punctuation, "
            "bracket/quote closure, or indentation correction without altering unrelated logic."
        ),
        "repeated": (
            "Previous syntax fix plan failed. Reconstruct the malformed statement cleanly using "
            "standard Python 3.10 syntax and verify AST validity."
        ),
        "verification": [
            "Code must parse cleanly with ast.parse() without SyntaxError or IndentationError.",
            "Preserve existing task calculations and output deliverables.",
        ],
    },
    ErrorType.IMPORT_ERROR: {
        "strategy_tag": "dependency_substitution",
        "primary": (
            "Replace missing third-party imports with Python standard library modules or approved "
            "pre-installed packages (pandas, numpy, matplotlib, seaborn, scipy, scikit-learn, pillow)."
        ),
        "repeated": (
            "Previous import substitution failed. Eliminate the unavailable module completely and "
            "re-implement using pure Python, NumPy, or Pandas."
        ),
        "verification": [
            "All top-level imports must resolve in the sandbox Python environment.",
        ],
    },
    ErrorType.DEPENDENCY_ERROR: {
        "strategy_tag": "dependency_alignment",
        "primary": (
            "Update deprecated or incompatible library API calls/arguments to match installed "
            "package signatures (pandas/matplotlib/numpy)."
        ),
        "repeated": (
            "Replace the incompatible helper call with a simpler, version-agnostic implementation."
        ),
        "verification": [
            "Library calls use standard arguments compatible with installed package versions.",
        ],
    },
    ErrorType.NAME_ERROR: {
        "strategy_tag": "symbol_scope_fix",
        "primary": (
            "Define or import the missing symbol before its first reference, or fix the identifier typo "
            "and ensure conditional branches initialize variables unconditionally."
        ),
        "repeated": (
            "Initialize all required variables at the top of their enclosing scope with safe defaults."
        ),
        "verification": [
            "All referenced variables, functions, and aliases are defined before execution reaches them.",
        ],
    },
    ErrorType.TYPE_ERROR: {
        "strategy_tag": "type_coercion_fix",
        "primary": (
            "Coerce incompatible types explicitly (e.g., pd.to_numeric(..., errors='coerce'), float(), int(), str()) "
            "and align function arguments with expected types."
        ),
        "repeated": (
            "Validate and normalize column/variable dtypes before arithmetic, grouping, or plotting."
        ),
        "verification": [
            "Operands and function parameters have compatible types at runtime.",
        ],
    },
    ErrorType.VALUE_ERROR: {
        "strategy_tag": "value_sanitization",
        "primary": (
            "Sanitize malformed strings, NaNs, unparseable dates, or empty collections prior to computation "
            "(errors='coerce', dropna(), non-empty guards)."
        ),
        "repeated": (
            "Add explicit input parsing validation and safe fallback defaults for invalid/empty rows."
        ),
        "verification": [
            "No unhandled ValueError on parsing, casting, or empty DataFrame slices.",
        ],
    },
    ErrorType.KEY_ERROR: {
        "strategy_tag": "column_normalization",
        "primary": (
            "Normalize DataFrame column names (strip whitespace, lowercase) and resolve target columns "
            "dynamically via case-insensitive/keyword/dtype matching instead of brittle hardcoded names."
        ),
        "repeated": (
            "Do NOT guess another static column literal. Inspect df.columns dynamically at runtime, match "
            "by keyword or numeric/date dtype, and fallback safely if exact header differs."
        ),
        "verification": [
            "Column lookups resolve dynamically against actual DataFrame headers without KeyError.",
            "Expected calculations and output files are produced.",
        ],
    },
    ErrorType.INDEX_ERROR: {
        "strategy_tag": "bounds_guard",
        "primary": (
            "Check collection/DataFrame length before positional indexing (.iloc[0], seq[idx]) and handle "
            "empty or shorter results safely."
        ),
        "repeated": (
            "Replace brittle positional indexing with safe .get(), iteration, or explicit non-empty guards."
        ),
        "verification": [
            "Positional lookups are guarded against empty or short sequences.",
        ],
    },
    ErrorType.FILE_ERROR: {
        "strategy_tag": "defensive_file_resolution",
        "primary": (
            "Verify os.path.exists() for input paths, match workspace filenames case-insensitively, "
            "and generate deterministic sample input data if no dataset was provided."
        ),
        "repeated": (
            "Scan workspace '.' for matching data files or create self-contained sample input matching the schema."
        ),
        "verification": [
            "All file reads check existence or resolve against workspace files cleanly.",
        ],
    },
    ErrorType.NETWORK_ERROR: {
        "strategy_tag": "offline_data_fallback",
        "primary": (
            "Remove external network/HTTP calls (sandbox runs with network disabled) and use local workspace "
            "files or self-contained synthetic data."
        ),
        "repeated": (
            "Eliminate all socket/requests/urllib network access and operate strictly offline."
        ),
        "verification": [
            "Zero external network connections attempted.",
        ],
    },
    ErrorType.TIMEOUT: {
        "strategy_tag": "algorithmic_vectorization",
        "primary": (
            "Eliminate infinite loops, blocking sleeps, or slow Python nested loops; replace with vectorized "
            "NumPy/Pandas operations or bounded chunked execution completing well under 30s."
        ),
        "repeated": (
            "Redesign the heavy computation with simplified complexity or request PlannerAgent replanning."
        ),
        "verification": [
            "No unbounded loops or blocking time.sleep() calls.",
            "Execution completes well below MAX_EXECUTION_TIME.",
        ],
    },
    ErrorType.MEMORY_LIMIT: {
        "strategy_tag": "memory_optimization",
        "primary": (
            "Keep peak RAM under 512 MB via chunked reading (chunksize=), dtype downcasting, avoiding "
            "large dense/Cartesian matrices, and freeing intermediates."
        ),
        "repeated": (
            "Process records strictly in streaming chunks and aggregate incrementally."
        ),
        "verification": [
            "Peak memory remains within sandbox cgroup limits (no OOM kill).",
        ],
    },
    ErrorType.CPU_LIMIT: {
        "strategy_tag": "cpu_optimization",
        "primary": (
            "Replace CPU-intensive brute-force iterations with vectorized or closed-form computations."
        ),
        "repeated": (
            "Request strategy replanning if algorithm cannot fit CPU quotas."
        ),
        "verification": [
            "Computation finishes within CPU limits.",
        ],
    },
    ErrorType.SECURITY_VIOLATION: {
        "strategy_tag": "security_sanitization",
        "primary": (
            "Remove forbidden modules (subprocess, ctypes, importlib) and prohibited calls (eval, exec, "
            "os.system, path traversal '..'); replace with safe local-workspace Python."
        ),
        "repeated": (
            "Request PlannerAgent replanning if the approach fundamentally requires restricted system calls."
        ),
        "verification": [
            "Code passes SecurityPolicyEngine static AST inspection with zero violations.",
        ],
    },
    ErrorType.OUTPUT_ERROR: {
        "strategy_tag": "deliverable_injection",
        "primary": (
            "Resolve False Success (exit 0 without required deliverables): configure headless Matplotlib "
            "(Agg), call plt.savefig(<expected_output>, dpi=120, bbox_inches='tight'), remove plt.show(), "
            "and print clear numerical calculations to stdout."
        ),
        "repeated": (
            "Verify exact expected output filenames on disk (>200 bytes) and confirm numerical stdout output."
        ),
        "verification": [
            "All required expected_outputs exist in workspace with file size > 200 bytes.",
            "Stdout contains numerical summary results when calculations are requested.",
        ],
    },
    ErrorType.LOGIC_ERROR: {
        "strategy_tag": "logic_and_guard_fix",
        "primary": (
            "Trace the non-zero exit/exception site, validate intermediate assumptions, and fix the failing "
            "control/data flow while keeping working parts intact."
        ),
        "repeated": (
            "Restructure the failing logic with defensive assertions or escalate to PlannerAgent replanning."
        ),
        "verification": [
            "Program exits with code 0 and satisfies all semantic validation checks.",
        ],
    },
    ErrorType.UNKNOWN_ERROR: {
        "strategy_tag": "defensive_diagnostic_repair",
        "primary": (
            "Add defensive guards around I/O, data transforms, and deliverable writes, and inspect stderr/stdout."
        ),
        "repeated": (
            "Escalate to PlannerAgent replanning if failure remains unexplained after consecutive retries."
        ),
        "verification": [
            "Program executes cleanly with exit code 0 and valid deliverables.",
        ],
    },
}


def get_remediation_guidance(
    error_type: ErrorType,
    is_repeated: bool = False,
    validation_failures: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Returns targeted remediation strategy metadata for a given ErrorType."""
    entry = REMEDIATION_PLAYBOOK.get(error_type, REMEDIATION_PLAYBOOK[ErrorType.UNKNOWN_ERROR])
    guidance = entry["repeated"] if is_repeated else entry["primary"]
    if validation_failures:
        guidance += " Validation failures to resolve: " + "; ".join(validation_failures)
    return {
        "strategy_tag": entry["strategy_tag"],
        "guidance": guidance,
        "verification": list(entry["verification"]),
    }


def validate_error_evidence(
    failing_code: str,
    latest_exec: Optional[ExecutionRecord],
    latest_error: Optional[ErrorRecord],
    latest_val: Optional[ValidationRecord],
    network_policy: NetworkPolicy = NetworkPolicy.DISABLED,
) -> Tuple[ErrorType, bool, List[str], Optional[str]]:
    """
    Independently validates the reported error against AST, security policy,
    execution telemetry, and semantic validation records.

    Returns:
        (validated_error_type, error_validated, validation_evidence, failing_line)
    """
    evidence: List[str] = []
    failing_line = latest_error.failing_line if latest_error else None

    # 1. Check AST syntax directly on failing_code
    if failing_code:
        try:
            ast.parse(failing_code)
        except SyntaxError as syn_err:
            evidence.append(f"AST verification confirmed SyntaxError at line {syn_err.lineno}: {syn_err.msg}")
            lines = failing_code.splitlines()
            if syn_err.lineno and 1 <= syn_err.lineno <= len(lines):
                failing_line = failing_line or lines[syn_err.lineno - 1].strip()
            return ErrorType.SYNTAX_ERROR, True, evidence, failing_line

        # 2. Check static security policy
        sec_report = SecurityPolicyEngine(network_policy=network_policy).inspect_code(failing_code)
        if not sec_report.allowed:
            evidence.extend(f"Security policy confirmed violation: {v}" for v in sec_report.violations)
            return ErrorType.SECURITY_VIOLATION, True, evidence, failing_line

    # 3. Check False Success (only when validation belongs to the latest exit-0 execution)
    val_matches_latest_exec = (
        latest_val is not None
        and (latest_exec is None or (latest_val.attempt == latest_exec.attempt and latest_exec.exit_code == 0))
    )
    if val_matches_latest_exec and not latest_val.passed and latest_val.is_false_success:
        evidence.append("Execution exited with code 0, but semantic validation failed (False Success).")
        evidence.extend(f"Validation failure: {f}" for f in latest_val.failures)
        return ErrorType.OUTPUT_ERROR, True, evidence, failing_line

    # 4. Validate runtime execution signals
    if latest_exec:
        if latest_exec.timeout or latest_exec.exit_code == 124:
            evidence.append(f"Execution timed out (exit_code={latest_exec.exit_code}, duration_ms={latest_exec.duration_ms:.0f}).")
            return ErrorType.TIMEOUT, True, evidence, failing_line

        if latest_exec.oom_killed or latest_exec.exit_code == 137:
            evidence.append(f"Process OOM killed (exit_code={latest_exec.exit_code}, memory_mb={latest_exec.memory_usage_mb:.1f}).")
            return ErrorType.MEMORY_LIMIT, True, evidence, failing_line

        classified_type, classified_msg, classified_line = ErrorClassifier.classify(
            exit_code=latest_exec.exit_code,
            stderr=latest_exec.stderr,
            stdout=latest_exec.stdout,
            oom_killed=latest_exec.oom_killed,
            timeout=latest_exec.timeout,
        )
        if classified_line and not failing_line:
            failing_line = classified_line

        reported_type = latest_error.error_type if latest_error else classified_type
        if latest_exec.exit_code != 0:
            evidence.append(f"Non-zero exit code ({latest_exec.exit_code}) confirmed.")
        if classified_msg:
            evidence.append(f"Classifier verified {classified_type.value}: {classified_msg}")
        if failing_line:
            evidence.append(f"Failing line located: {failing_line}")

        # Trust deterministic classifier if reported type was UNKNOWN_ERROR
        final_type = classified_type if reported_type == ErrorType.UNKNOWN_ERROR else reported_type
        return final_type, bool(evidence), evidence, failing_line

    if latest_error:
        evidence.append(f"Error record present: {latest_error.error_type.value} - {latest_error.error_message}")
        return latest_error.error_type, True, evidence, failing_line

    return ErrorType.UNKNOWN_ERROR, False, ["No execution or error record available to validate."], None


def build_targeted_recovery_path(
    error_type: ErrorType,
    error_message: str = "",
    stderr: str = "",
    failing_line: Optional[str] = None,
    expected_outputs: Optional[List[str]] = None,
    validation_failures: Optional[List[str]] = None,
    available_files: Optional[List[str]] = None,
    is_repeated: bool = False,
) -> List[RecoveryStep]:
    """
    Constructs a concrete, ordered, error-specific recovery path (fix plan)
    tailored with extracted runtime symbols, lines, and expected deliverables.
    """
    combined = f"{error_message}\n{stderr}"
    expected_outputs = expected_outputs or ["sales_chart.png"]

    if error_type == ErrorType.SYNTAX_ERROR:
        line_match = re.search(r"line\s+(\d+)", combined)
        line_hint = f"line {line_match.group(1)}" if line_match else (failing_line or "reported syntax line")
        return [
            RecoveryStep(
                step=1,
                action="Inspect the failing line for unclosed parentheses, brackets, quotes, or missing colons.",
                target=line_hint,
                rationale="Python parser aborted before execution due to malformed syntax.",
            ),
            RecoveryStep(
                step=2,
                action="Apply minimal surgical syntax correction while preserving all surrounding logic.",
                target=failing_line or line_hint,
            ),
            RecoveryStep(
                step=3,
                action="Verify the resulting module parses cleanly with Python 3.10 AST.",
                rationale="Prevents repeat SyntaxError on next sandbox execution.",
            ),
        ]

    if error_type == ErrorType.KEY_ERROR:
        key_match = re.search(r"KeyError:\s*['\"]([^'\"]+)['\"]", combined)
        missing_key = key_match.group(1) if key_match else "target column"
        return [
            RecoveryStep(
                step=1,
                action="Normalize DataFrame column headers (strip whitespace and lowercase) immediately after loading.",
                target="df.columns",
                rationale=f"Lookup for '{missing_key}' failed due to header mismatch or casing.",
            ),
            RecoveryStep(
                step=2,
                action=(
                    "Do not hardcode a single column literal; resolve columns dynamically via case-insensitive "
                    "matching, keyword matching, or numeric dtype fallback."
                    if is_repeated
                    else f"Replace hardcoded access to '{missing_key}' with a safe dynamic column resolver."
                ),
                target=failing_line or f"df['{missing_key}']",
            ),
            RecoveryStep(
                step=3,
                action=f"Preserve downstream aggregations and save required deliverables ({', '.join(expected_outputs)}).",
                target=", ".join(expected_outputs),
            ),
        ]

    if error_type == ErrorType.OUTPUT_ERROR:
        missing = ", ".join(expected_outputs)
        steps = [
            RecoveryStep(
                step=1,
                action="Configure Matplotlib with headless Agg backend before plotting and replace plt.show() if present.",
                target="matplotlib.use('Agg')",
                rationale="Containerized sandbox has no display server; plt.show() does not save artifacts.",
            ),
            RecoveryStep(
                step=2,
                action=f"Explicitly write required deliverable file(s) ({missing}) to the workspace using plt.savefig(..., dpi=120, bbox_inches='tight') and plt.close().",
                target=missing,
                rationale="Validator flagged False Success: exit code 0 without expected output file.",
            ),
        ]
        if validation_failures and any("stdout" in f.lower() or "numerical" in f.lower() for f in validation_failures):
            steps.append(
                RecoveryStep(
                    step=3,
                    action="Print computed numerical summary/aggregations clearly to stdout.",
                    target="stdout",
                    rationale="Semantic validation requires quantitative calculation output.",
                )
            )
        return steps

    if error_type == ErrorType.TIMEOUT:
        return [
            RecoveryStep(
                step=1,
                action="Remove any unbounded loops (while True) or blocking time.sleep() calls.",
                target=failing_line or "loop / sleep construct",
                rationale="Execution exceeded sandbox timeout limit.",
            ),
            RecoveryStep(
                step=2,
                action="Replace nested Python loops with vectorized NumPy/Pandas operations or bounded iterations.",
                rationale="Ensures execution completes well within 30s timeout.",
            ),
            RecoveryStep(
                step=3,
                action=f"Compute required aggregations and save outputs ({', '.join(expected_outputs)}).",
                target=", ".join(expected_outputs),
            ),
        ]

    if error_type == ErrorType.MEMORY_LIMIT:
        return [
            RecoveryStep(
                step=1,
                action="Stream large datasets using chunksize= and downcast numeric columns to float32/int32.",
                target="DataFrame loading / matrices",
                rationale="Container hit 512 MB OOM limit (exit code 137).",
            ),
            RecoveryStep(
                step=2,
                action="Eliminate large intermediate copies/Cartesian merges and call gc.collect() after aggregation.",
            ),
        ]

    if error_type == ErrorType.FILE_ERROR:
        fnf_match = re.search(r"No such file or directory:\s*['\"]([^'\"]+)['\"]", combined)
        missing_file = fnf_match.group(1) if fnf_match else "input file"
        avail_hint = ", ".join(available_files) if available_files else "workspace directory '.'"
        return [
            RecoveryStep(
                step=1,
                action=f"Check os.path.exists() for '{missing_file}' and match available workspace files ({avail_hint}) case-insensitively.",
                target=missing_file,
            ),
            RecoveryStep(
                step=2,
                action="If no input file exists in the workspace, generate deterministic sample input data matching the task schema.",
                target=missing_file,
            ),
        ]

    if error_type == ErrorType.IMPORT_ERROR:
        mod_match = re.search(r"No module named ['\"]([^'\"]+)['\"]", combined)
        missing_mod = mod_match.group(1) if mod_match else "missing package"
        return [
            RecoveryStep(
                step=1,
                action=f"Remove import of unavailable module '{missing_mod}'.",
                target=missing_mod,
            ),
            RecoveryStep(
                step=2,
                action="Re-implement the required functionality using stdlib or approved packages (pandas, numpy, matplotlib).",
            ),
        ]

    if error_type == ErrorType.SECURITY_VIOLATION:
        return [
            RecoveryStep(
                step=1,
                action="Remove all prohibited imports (subprocess, ctypes, importlib) and unsafe calls (eval, exec, os.system, '..').",
                target=failing_line or "security violation",
            ),
            RecoveryStep(
                step=2,
                action="Use safe pure-Python / Pandas / Matplotlib operations confined to the task workspace.",
            ),
        ]

    return [
        RecoveryStep(
            step=1,
            action=f"Inspect and resolve {error_type.value}: {error_message or 'runtime failure'}.",
            target=failing_line or "failing operation",
        ),
        RecoveryStep(
            step=2,
            action="Add defensive input/null checks around data transformations.",
        ),
        RecoveryStep(
            step=3,
            action=f"Verify outputs ({', '.join(expected_outputs)}) and summary metrics are produced cleanly.",
            target=", ".join(expected_outputs),
        ),
    ]


def extract_structured_from_raw(raw_text: str) -> Dict[str, Any]:
    """Extracts a JSON object from LLM text even if wrapped in markdown or commentary."""
    if not raw_text:
        return {}
    json_match = re.search(r"\{[\s\S]*\}", raw_text.strip())
    if not json_match:
        return {}
    try:
        parsed = json.loads(json_match.group(0))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}
