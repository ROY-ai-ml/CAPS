"""Context-Engineered KV Cache & Progressive Summarization Memory for Recovery Agent."""
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import re
from typing import Any, Dict, List, Optional

from app.schemas.enums import ErrorType


def _hash_code(code: str) -> str:
    """Short deterministic content hash for a code version."""
    normalized = "\n".join(l.rstrip() for l in (code or "").strip().splitlines() if l.strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def normalize_error_signature(error_type: ErrorType, error_message: str) -> str:
    """
    Produces a case-insensitive, whitespace-normalized error signature that preserves
    specific identifiers (e.g. KeyError: 'a' vs KeyError: 'b') while treating
    casing/whitespace variants (e.g. 'Revenue' vs 'revenue') as identical.
    """
    first_line = (error_message or "").strip().splitlines()[0] if (error_message or "").strip() else ""
    collapsed = re.sub(r"\s+", " ", first_line).strip().lower()
    # Strip volatile hex memory addresses like 0x7f9a1234abcd
    collapsed = re.sub(r"0x[0-9a-f]+", "<addr>", collapsed)
    return f"{error_type.value}:{collapsed}"


def _summarize_diff(diff_text: Optional[str], max_lines: int = 12) -> str:
    """Produces a compact summary of a unified diff for context-window efficiency."""
    if not diff_text:
        return "No code diff."
    changed = [
        line for line in diff_text.splitlines()
        if (line.startswith("+") or line.startswith("-"))
        and not line.startswith("+++")
        and not line.startswith("---")
    ]
    if not changed:
        return "No textual diff."
    added = sum(1 for l in changed if l.startswith("+"))
    removed = sum(1 for l in changed if l.startswith("-"))
    preview = " | ".join(changed[:max_lines])
    if len(changed) > max_lines:
        preview += f" ... (+{len(changed) - max_lines} more diff lines)"
    return f"+{added}/-{removed} lines: {preview}"


@dataclass
class RecoveryCacheEntry:
    """Cached diagnosis, fix plan, resulting code change, and outcome for a single attempt."""

    cache_key: str
    task_id: str
    attempt: int
    error_type: ErrorType
    error_signature: str
    error_message: str
    code_hash: str
    diff_summary: str  # Diff applied in response to this plan (updated on next attempt)
    diagnosis_summary: str
    repair_strategy: str
    strategy_tag: str
    recovery_path_summary: str
    incoming_diff_summary: str = "Initial version (no parent diff)."
    outcome: str = "pending"  # pending | resolved_previous_error_new_error | caused_regression_new_error | same_error_persisted | succeeded
    strategy_relation: str = "initial"  # initial | unresolved_same_error | caused_by_previous_strategy | independent_new_error
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_compact_line(self) -> str:
        """One-line compressed summary for the progressive rolling context window."""
        return (
            f"[Attempt {self.attempt} | {self.error_type.value} | outcome={self.outcome}] "
            f"Strategy='{self.repair_strategy}' -> ResultingChange=({self.diff_summary[:120]}) "
            f"-> Path=({self.recovery_path_summary[:120]})"
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "attempt": self.attempt,
            "error_type": self.error_type.value,
            "error_signature": self.error_signature,
            "code_hash": self.code_hash,
            "incoming_diff_summary": self.incoming_diff_summary,
            "diff_summary": self.diff_summary,
            "diagnosis_summary": self.diagnosis_summary,
            "repair_strategy": self.repair_strategy,
            "strategy_tag": self.strategy_tag,
            "recovery_path_summary": self.recovery_path_summary,
            "outcome": self.outcome,
            "strategy_relation": self.strategy_relation,
        }


class RecoveryKVCache:
    """
    Task/session-scoped KV cache implementing context engineering for RecoveryAgent:
      - Stable immutable task prefix (cache-friendly prompt structure)
      - O(1) KV lookup by attempt key, normalized error signature, and code hash
      - Progressive bounded rolling summarization across attempts
      - Pairs each recovery plan with the code change made in response to it
      - Automatic transition classification:
          * 'first_failure'
          * 'same_error_repeated' (catches consecutive AND A->B->A recurrences; blocks failed strategies)
          * 'new_error_after_code_change' (promotes prior fix to active_invariants so it isn't regressed!)
    """

    def __init__(self, task_id: str, max_summary_entries: int = 8):
        self.task_id = task_id
        self.max_summary_entries = max_summary_entries
        self.stable_prefix: Dict[str, Any] = {}
        self.kv_store: Dict[str, RecoveryCacheEntry] = {}
        self.attempt_order: List[str] = []
        self.signature_index: Dict[str, List[str]] = {}
        self.code_index: Dict[str, List[str]] = {}
        self.active_invariants: List[str] = []
        self.blocked_strategies: List[str] = []
        self.regression_notes: List[str] = []
        self.rolling_summary: str = ""

    def set_stable_prefix(
        self,
        original_task: str,
        plan: Optional[Dict[str, Any]],
        expected_outputs: List[str],
        available_files: List[str],
    ) -> Dict[str, Any]:
        """Initializes the immutable task prefix once per session for prompt-cache stability."""
        if not self.stable_prefix:
            self.stable_prefix = {
                "task_id": self.task_id,
                "original_task": original_task,
                "plan_goal": (plan or {}).get("goal", original_task),
                "expected_outputs": expected_outputs,
                "available_files": available_files,
            }
        return self.stable_prefix

    def evaluate_transition(
        self,
        current_error_type: ErrorType,
        current_error_signature: str,
        response_diff_from_parent: Optional[str] = None,
        current_error_message: str = "",
        current_failing_line: Optional[str] = None,
    ) -> str:
        """
        Compares the current failure against prior cached entries, attaches the code diff
        produced in response to the prior plan, checks whether the previous strategy caused
        the current error vs. being an independent new error, and updates outcomes/invariants.

        Returns one of: 'first_failure', 'same_error_repeated', 'new_error_after_code_change'.
        """
        self._last_strategy_relation = "initial"
        self._last_relation_evidence: List[str] = []

        if not self.attempt_order:
            return "first_failure"

        last_key = self.attempt_order[-1]
        prev_entry = self.kv_store[last_key]

        # Pair the previous plan with the code change that was made in response to it
        if response_diff_from_parent is not None:
            prev_entry.diff_summary = _summarize_diff(response_diff_from_parent)

        # Match normalized error signature across ALL prior attempts (catches consecutive AND A->B->A)
        prior_matching_keys = list(self.signature_index.get(current_error_signature, []))
        is_consecutive_same = prev_entry.error_signature == current_error_signature
        is_recurrence = len(prior_matching_keys) > 0

        if is_consecutive_same or is_recurrence:
            self._last_strategy_relation = "unresolved_same_error"
            self._last_relation_evidence = [
                f"Error signature '{current_error_signature}' matches prior attempt(s)."
            ]
            if is_consecutive_same:
                prev_entry.outcome = "same_error_persisted"
            else:
                prev_entry.outcome = "resolved_previous_error_new_error"
                invariant = (
                    f"Preserve Attempt {prev_entry.attempt} fix for {prev_entry.error_type.value}: "
                    f"{prev_entry.repair_strategy}"
                )
                if invariant not in self.active_invariants:
                    self.active_invariants.append(invariant)

            for m_key in prior_matching_keys:
                m_entry = self.kv_store[m_key]
                if m_entry.repair_strategy and m_entry.repair_strategy not in self.blocked_strategies:
                    self.blocked_strategies.append(m_entry.repair_strategy)
            self._rebuild_rolling_summary()
            return "same_error_repeated"

        # Different error appeared after the previous code change -> assess causal relation!
        relation, rel_evidence = self._assess_strategy_relation(
            prev_entry=prev_entry,
            response_diff=response_diff_from_parent,
            current_error_type=current_error_type,
            current_error_message=current_error_message,
            current_failing_line=current_failing_line,
        )
        self._last_strategy_relation = relation
        self._last_relation_evidence = rel_evidence

        if relation == "caused_by_previous_strategy":
            prev_entry.outcome = "caused_regression_new_error"
            note = (
                f"Attempt {prev_entry.attempt} strategy ('{prev_entry.repair_strategy}') likely introduced "
                f"{current_error_type.value}: {'; '.join(rel_evidence)}"
            )
            if note not in self.regression_notes:
                self.regression_notes.append(note)
        else:
            prev_entry.outcome = "resolved_previous_error_new_error"
            invariant = (
                f"Preserve Attempt {prev_entry.attempt} fix for {prev_entry.error_type.value}: "
                f"{prev_entry.repair_strategy}"
            )
            if invariant not in self.active_invariants:
                self.active_invariants.append(invariant)

        self._rebuild_rolling_summary()
        return "new_error_after_code_change"

    def _assess_strategy_relation(
        self,
        prev_entry: RecoveryCacheEntry,
        response_diff: Optional[str],
        current_error_type: ErrorType,
        current_error_message: str,
        current_failing_line: Optional[str],
    ) -> tuple[str, List[str]]:
        """
        Determines whether a new error after a code change was likely caused by the
        previous recovery strategy/edit ('caused_by_previous_strategy') or is an
        unrelated new issue ('independent_new_error').
        """
        evidence: List[str] = []
        added_lines = [
            line[1:].strip()
            for line in (response_diff or "").splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        added_text = "\n".join(added_lines)
        strat_text = f"{prev_entry.repair_strategy} {prev_entry.recovery_path_summary}".lower()
        strat_tokens = {
            tok for tok in re.findall(r"[a-z_][a-z0-9_]{2,}", strat_text)
            if tok not in {"the", "and", "for", "with", "from", "into", "target", "step", "coding_agent", "planner_agent"}
        }

        # 1. Failing line from traceback was newly added/edited AND overlaps with the prior strategy
        if current_failing_line and added_lines:
            clean_fail = current_failing_line.strip()
            if clean_fail and any(clean_fail in added for added in added_lines):
                fail_tokens = set(re.findall(r"[a-z_][a-z0-9_]{2,}", clean_fail.lower()))
                if (fail_tokens & strat_tokens) or current_error_type in {
                    ErrorType.SYNTAX_ERROR,
                    ErrorType.NAME_ERROR,
                    ErrorType.IMPORT_ERROR,
                }:
                    evidence.append(
                        f"Failing line '{clean_fail}' was introduced in Attempt {prev_entry.attempt}'s edit."
                    )

        # 2. Implementation regressions (SyntaxError / NameError / ImportError / TypeError / ValueError)
        #    referencing an identifier/module added in the previous edit
        if current_error_type in {
            ErrorType.SYNTAX_ERROR,
            ErrorType.NAME_ERROR,
            ErrorType.IMPORT_ERROR,
            ErrorType.TYPE_ERROR,
            ErrorType.VALUE_ERROR,
        } and added_lines:
            quoted_symbols = re.findall(r"['\"]([A-Za-z_][A-Za-z0-9_.]*)['\"]", current_error_message or "")
            for sym in quoted_symbols:
                if re.search(rf"\b{re.escape(sym)}\b", added_text):
                    if current_error_type in {ErrorType.SYNTAX_ERROR, ErrorType.NAME_ERROR, ErrorType.IMPORT_ERROR} or (
                        sym.lower() in strat_text
                    ):
                        evidence.append(
                            f"Symbol '{sym}' in {current_error_type.value} was added/modified by Attempt {prev_entry.attempt}'s edit."
                        )
            if current_error_type == ErrorType.SYNTAX_ERROR and not evidence:
                evidence.append(
                    f"SyntaxError appeared immediately after Attempt {prev_entry.attempt}'s code modification."
                )

        # 3. Any error message directly citing a symbol/construct mentioned in the prior strategy
        if not evidence and current_error_message:
            quoted = re.findall(r"['\"]([A-Za-z_][A-Za-z0-9_]{2,})['\"]", current_error_message)
            for sym in quoted:
                if sym.lower() in strat_text and sym.lower() in added_text.lower():
                    evidence.append(
                        f"Target '{sym}' was altered per Attempt {prev_entry.attempt}'s strategy and now fails."
                    )

        if evidence:
            return "caused_by_previous_strategy", evidence
        return "independent_new_error", [
            f"No causal overlap detected with Attempt {prev_entry.attempt}'s edit; treating as independent new error."
        ]

    def mark_latest_succeeded(self, response_diff_from_parent: Optional[str] = None):
        """Marks the most recent recovery entry as succeeded and attaches the winning code diff."""
        if self.attempt_order:
            last_entry = self.kv_store[self.attempt_order[-1]]
            if response_diff_from_parent is not None:
                last_entry.diff_summary = _summarize_diff(response_diff_from_parent)
            last_entry.outcome = "succeeded"
            self._rebuild_rolling_summary()

    def record_entry(
        self,
        attempt: int,
        error_type: ErrorType,
        error_signature: str,
        error_message: str,
        code: str,
        diff_from_parent: Optional[str],
        diagnosis: str,
        repair_strategy: str,
        strategy_tag: str,
        recovery_path_summary: str,
        strategy_relation: str = "initial",
    ) -> RecoveryCacheEntry:
        """Stores a new RecoveryCacheEntry in the KV store and refreshes rolling summary."""
        cache_key = f"{self.task_id}:attempt_{attempt}"
        code_hash = _hash_code(code)
        entry = RecoveryCacheEntry(
            cache_key=cache_key,
            task_id=self.task_id,
            attempt=attempt,
            error_type=error_type,
            error_signature=error_signature,
            error_message=error_message,
            code_hash=code_hash,
            diff_summary="Pending next code generation.",
            incoming_diff_summary=_summarize_diff(diff_from_parent) if diff_from_parent else "Initial version (no parent diff).",
            diagnosis_summary=diagnosis[:240],
            repair_strategy=repair_strategy,
            strategy_tag=strategy_tag,
            recovery_path_summary=recovery_path_summary,
            strategy_relation=strategy_relation,
        )

        self.kv_store[cache_key] = entry
        if cache_key not in self.attempt_order:
            self.attempt_order.append(cache_key)

        sig_keys = self.signature_index.setdefault(error_signature, [])
        if cache_key not in sig_keys:
            sig_keys.append(cache_key)

        code_keys = self.code_index.setdefault(code_hash, [])
        if cache_key not in code_keys:
            code_keys.append(cache_key)

        self._rebuild_rolling_summary()
        return entry

    def lookup_same_error_history(
        self,
        error_signature: str,
        error_type: ErrorType,
    ) -> List[Dict[str, Any]]:
        """O(1) KV lookup for prior attempts that hit the same normalized error signature."""
        matched_keys = list(self.signature_index.get(error_signature, []))
        return [self.kv_store[k].to_dict() for k in matched_keys]

    def build_context_payload(
        self,
        current_error_type: ErrorType,
        current_error_signature: str,
        transition_type: str,
        latest_diff: Optional[str],
    ) -> Dict[str, Any]:
        """Builds the context-engineered memory block injected into the RecoveryAgent prompt."""
        same_error_hits = self.lookup_same_error_history(current_error_signature, current_error_type)
        return {
            "cache_hits": len(self.attempt_order),
            "transition_type": transition_type,
            "strategy_relation": getattr(self, "_last_strategy_relation", "initial"),
            "relation_evidence": list(getattr(self, "_last_relation_evidence", [])),
            "rolling_summary": self.rolling_summary or "No prior recovery attempts in cache.",
            "active_invariants": list(self.active_invariants),
            "blocked_strategies": list(self.blocked_strategies),
            "regression_notes": list(self.regression_notes),
            "same_error_prior_hits": same_error_hits,
            "latest_code_change_diff": _summarize_diff(latest_diff, max_lines=20),
        }

    def get_summary_snapshot(self) -> Dict[str, Any]:
        """Returns serializable summary for TaskContext, API, and logging."""
        return {
            "entries_count": len(self.attempt_order),
            "rolling_summary": self.rolling_summary,
            "active_invariants": list(self.active_invariants),
            "blocked_strategies": list(self.blocked_strategies),
            "regression_notes": list(self.regression_notes),
            "entries": [self.kv_store[k].to_dict() for k in self.attempt_order],
        }

    def _rebuild_rolling_summary(self):
        """Compresses prior attempts into a bounded, structured memory summary."""
        if not self.attempt_order:
            self.rolling_summary = ""
            return

        recent_keys = self.attempt_order[-self.max_summary_entries:]
        lines = [self.kv_store[k].to_compact_line() for k in recent_keys]
        if len(self.attempt_order) > self.max_summary_entries:
            omitted = len(self.attempt_order) - self.max_summary_entries
            lines.insert(0, f"[{omitted} earlier attempt(s) compacted]")
        if self.active_invariants:
            lines.append("INVARIANTS TO PRESERVE: " + " | ".join(self.active_invariants))
        if self.blocked_strategies:
            lines.append("BLOCKED STRATEGIES (FAILED): " + " | ".join(self.blocked_strategies))
        self.rolling_summary = "\n".join(lines)


class RecoveryMemoryStore:
    """Bounded in-memory LRU registry mapping task_id/session_id -> RecoveryKVCache."""

    def __init__(self, max_sessions: int = 256):
        self._max_sessions = max_sessions
        self._caches: "OrderedDict[str, RecoveryKVCache]" = OrderedDict()

    def get_or_create(self, task_id: str) -> RecoveryKVCache:
        if task_id in self._caches:
            self._caches.move_to_end(task_id)
            return self._caches[task_id]
        return self.reset(task_id)

    def reset(self, task_id: str) -> RecoveryKVCache:
        """Creates a fresh cache for task_id while strictly enforcing max_sessions LRU."""
        if task_id in self._caches:
            self._caches.pop(task_id)
        cache = RecoveryKVCache(task_id=task_id)
        self._caches[task_id] = cache
        while len(self._caches) > self._max_sessions:
            self._caches.popitem(last=False)
        return cache

    def clear(self, task_id: Optional[str] = None):
        if task_id is None:
            self._caches.clear()
        else:
            self._caches.pop(task_id, None)


# Shared process-wide session cache store
recovery_memory_store = RecoveryMemoryStore()
