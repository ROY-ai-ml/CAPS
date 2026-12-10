"""History-Aware Error Validation & Context-Engineered Recovery-Path Agent."""
import json
import re
from typing import Any, Dict, List, Optional, Set

from app.agents.master.context import (
    ErrorRecord,
    ExecutionRecord,
    RepairRecord,
    TaskContext,
    ValidationRecord,
)
from app.agents.recovery.memory import (
    RecoveryKVCache,
    RecoveryMemoryStore,
    normalize_error_signature,
    recovery_memory_store,
)
from app.agents.recovery.schemas import RecoveryDecision
from app.agents.recovery.strategies import (
    build_targeted_recovery_path,
    extract_structured_from_raw,
    get_remediation_guidance,
    validate_error_evidence,
)
from app.core.logging import logger
from app.llm.base import BaseLLMProvider
from app.llm.factory import get_llm_provider
from app.schemas.enums import ErrorType, NetworkPolicy


class RecoveryAgent:
    """
    Validates runtime and semantic failures against execution history, AST, and
    security/validation signals, maintains a context-engineered KV cache of prior
    attempts/diffs/summaries, and produces a targeted recovery path (fix plan)
    for the next agent (CodingAgent or PlannerAgent) to implement.

    By design, RecoveryAgent does NOT rewrite or modify source code directly.
    """

    def __init__(
        self,
        llm_provider: Optional[BaseLLMProvider] = None,
        network_policy: NetworkPolicy = NetworkPolicy.DISABLED,
        memory_store: Optional[RecoveryMemoryStore] = None,
    ):
        self.llm = llm_provider or get_llm_provider()
        self.network_policy = network_policy
        self.memory_store = memory_store or recovery_memory_store

    async def validate_and_plan_recovery(self, context: TaskContext) -> RecoveryDecision:
        """Primary entry point: validates the failure and generates a targeted recovery path."""
        return await self.diagnose_and_repair(context)

    async def diagnose_and_repair(self, context: TaskContext) -> RecoveryDecision:
        """
        Inspects the latest failure in `context`, updates & queries the session KV cache
        (progressive summarization + invariants + blocked strategies), checks prior
        attempts, and returns a structured RecoveryDecision for the next agent.
        """
        latest_code_ver = context.get_latest_code()
        latest_exec = context.get_latest_execution()
        latest_error = context.get_latest_error()
        latest_val = context.get_latest_validation()

        failing_code = latest_code_ver.source_code if latest_code_ver else ""
        latest_diff = latest_code_ver.diff_from_parent if latest_code_ver else None

        # 1. Deterministically validate error type & gather concrete evidence
        validated_error_type, error_validated, evidence, failing_line = validate_error_evidence(
            failing_code=failing_code,
            latest_exec=latest_exec,
            latest_error=latest_error,
            latest_val=latest_val,
            network_policy=self.network_policy,
        )
        diagnosed_error_msg = (
            latest_error.error_message
            if latest_error and latest_error.error_message
            else (evidence[0] if evidence else f"Detected {validated_error_type.value}")
        )
        error_signature = normalize_error_signature(validated_error_type, diagnosed_error_msg)

        # 2. Initialize or retrieve session KV Cache (context engineering memory)
        kv_cache = self._get_or_init_kv_cache(context)
        expected_outputs = self._extract_expected_outputs(context.plan)
        cache_prefix = kv_cache.set_stable_prefix(
            original_task=context.prompt,
            plan=context.plan,
            expected_outputs=expected_outputs,
            available_files=context.files_available,
        )
        transition_type = kv_cache.evaluate_transition(
            current_error_type=validated_error_type,
            current_error_signature=error_signature,
            response_diff_from_parent=latest_diff,
            current_error_message=diagnosed_error_msg,
            current_failing_line=failing_line,
        )
        kv_context = kv_cache.build_context_payload(
            current_error_type=validated_error_type,
            current_error_signature=error_signature,
            transition_type=transition_type,
            latest_diff=latest_diff,
        )
        strategy_relation = kv_context["strategy_relation"]
        relation_evidence = kv_context["relation_evidence"]

        # 3. Align trajectory records by attempt number & merge blocked strategies
        exec_by_attempt: Dict[int, ExecutionRecord] = {e.attempt: e for e in context.execution_history}
        err_by_attempt: Dict[int, ErrorRecord] = {e.attempt: e for e in context.error_history}
        rep_by_attempt: Dict[int, RepairRecord] = {r.attempt: r for r in context.repair_history}
        val_by_attempt: Dict[int, ValidationRecord] = {v.attempt: v for v in context.validation_history}

        trajectory: List[Dict[str, Any]] = []
        avoid_strategies: List[str] = list(kv_cache.blocked_strategies)

        for code_ver in context.code_versions:
            attempt_num = code_ver.version
            exec_rec = exec_by_attempt.get(attempt_num)
            err = err_by_attempt.get(attempt_num)
            rep = rep_by_attempt.get(attempt_num)
            val = val_by_attempt.get(attempt_num)

            if rep and rep.repair_strategy and rep.repair_strategy not in avoid_strategies:
                # Only block strategies whose associated error signature matches the current one
                err_sig = (
                    normalize_error_signature(err.error_type, err.error_message)
                    if err
                    else normalize_error_signature(rep.error_type, rep.diagnosis)
                )
                if err_sig == error_signature:
                    avoid_strategies.append(rep.repair_strategy)

            trajectory.append({
                "attempt": attempt_num,
                "version_tag": code_ver.version_tag,
                "agent": code_ver.agent,
                "modification_reason": code_ver.modification_reason,
                "exit_code": exec_rec.exit_code if exec_rec else None,
                "duration_ms": round(exec_rec.duration_ms, 2) if exec_rec else None,
                "oom_killed": exec_rec.oom_killed if exec_rec else False,
                "timeout": exec_rec.timeout if exec_rec else False,
                "error_type": err.error_type.value if err else "None",
                "error_message": err.error_message if err else "Clean execution",
                "failing_line": err.failing_line if err else None,
                "validation_passed": val.passed if val else None,
                "is_false_success": val.is_false_success if val else False,
                "validation_failures": val.failures if val else [],
                "previous_recovery_strategy": rep.repair_strategy if rep else "None",
                "previous_diagnosis": rep.diagnosis if rep else None,
                "diff_from_parent": code_ver.diff_from_parent,
            })

        is_repeated = context.is_repeated_failure() or (transition_type == "same_error_repeated")
        validation_failures = latest_val.failures if (latest_val and not latest_val.passed) else []
        playbook = get_remediation_guidance(
            error_type=validated_error_type,
            is_repeated=is_repeated,
            validation_failures=validation_failures,
        )

        # 4. Query LLM with prefix-stable KV context + active failure details
        system_prompt = (
            "You are the Lead Recovery & Diagnostics Architect in the ReRun Autonomous Platform.\n"
            "Your role is ONLY to:\n"
            "  (1) Validate the observed error against runtime/AST/validation evidence,\n"
            "  (2) Leverage the KV-cached summary of prior attempts, code diffs, and active invariants, and\n"
            "  (3) Produce a targeted, step-by-step recovery path (fix plan) for the next agent to implement.\n"
            "CRITICAL: Do NOT rewrite or output source code. The Coding Agent or Planner Agent will apply your fix plan.\n"
            "Requirements:\n"
            "1. Output MUST be valid JSON with keys: 'error_validated', 'diagnosis', 'error_type', 'root_cause', "
            "'repair_strategy', 'recovery_path' (list of {step, action, target, rationale}), "
            "'next_agent_instructions', 'expected_verification', 'confidence', 'needs_replan'.\n"
            "2. If kv_memory_context.transition_type == 'new_error_after_code_change', preserve all active_invariants "
            "from previous working fixes while resolving the new error.\n"
            "3. Never recommend any strategy listed in 'avoid_strategies' or 'blocked_strategies'.\n"
            "4. Set 'needs_replan': true only if the overall plan/algorithm is fundamentally flawed or repeatedly looping."
        )

        # Prefix-stable payload ordering: immutable task prefix -> KV memory summary -> active failure
        user_content: Dict[str, Any] = {
            "cache_prefix": cache_prefix,
            "kv_memory_context": kv_context,
            "current_attempt": context.current_attempt,
            "max_retries": context.max_retries,
            "produced_artifacts": [a.get("filename") for a in context.artifacts],
            "numbered_failing_code": self._with_line_numbers(failing_code),
            "latest_exit_code": latest_exec.exit_code if latest_exec else 1,
            "latest_stderr": latest_exec.stderr if latest_exec else "",
            "latest_stdout": latest_exec.stdout if latest_exec else "",
            "validated_error_type": validated_error_type.value,
            "error_validated": error_validated,
            "validation_evidence": evidence,
            "diagnosed_error_message": diagnosed_error_msg,
            "traceback_clean": latest_error.traceback_clean if latest_error else "",
            "failing_line": failing_line,
            "validation_feedback": {
                "is_false_success": latest_val.is_false_success if latest_val else False,
                "failures": validation_failures,
                "explanation": latest_val.explanation if latest_val else "",
            },
            "targeted_remediation_playbook": playbook,
            "avoid_strategies": avoid_strategies,
            "repeated_failure_alert": is_repeated,
            "consecutive_identical_errors": context.consecutive_identical_errors,
            "history_trajectory": trajectory,
        }

        if latest_val and latest_val.is_false_success:
            user_content["false_success_detected"] = True

        if transition_type == "same_error_repeated":
            user_content["CRITICAL_INSTRUCTION"] = (
                f"SAME ERROR REPEATED ({validated_error_type.value}): Prior code change did not resolve this error. "
                "Consult kv_memory_context.same_error_prior_hits, DO NOT repeat blocked_strategies, "
                "and either pivot to a genuinely different recovery path or set needs_replan=true."
            )
        elif transition_type == "new_error_after_code_change":
            if strategy_relation == "caused_by_previous_strategy":
                user_content["CONTEXT_TRANSITION_NOTE"] = (
                    f"CAUSAL REGRESSION DETECTED ({validated_error_type.value}): The previous strategy/code edit "
                    f"likely caused this new error ({'; '.join(relation_evidence)}). "
                    "Revise/correct that edit rather than blindly preserving the broken change."
                )
            else:
                user_content["CONTEXT_TRANSITION_NOTE"] = (
                    f"INDEPENDENT NEW ERROR ({validated_error_type.value}): Previous code change resolved the "
                    "earlier error with no causal regression. Preserve kv_memory_context.active_invariants "
                    "while fixing this new error."
                )

        data, llm_failed = await self._query_llm(
            prompt=json.dumps(user_content, indent=2),
            system_prompt=system_prompt,
        )

        fallback_applied = llm_failed
        needs_replan = RecoveryDecision.parse_bool(data.get("needs_replan", False))

        # 5. Build or validate structured recovery_path
        normalized_steps = RecoveryDecision.normalize_recovery_path(data.get("recovery_path"))
        deterministic_steps = build_targeted_recovery_path(
            error_type=validated_error_type,
            error_message=diagnosed_error_msg,
            stderr=latest_exec.stderr if latest_exec else "",
            failing_line=failing_line,
            expected_outputs=expected_outputs,
            validation_failures=validation_failures,
            available_files=context.files_available,
            is_repeated=is_repeated,
        )

        if not normalized_steps:
            recovery_path = [s.model_dump() for s in deterministic_steps]
            fallback_applied = True
        else:
            recovery_path = [s.model_dump() for s in normalized_steps]

        # 6. Anti-loop check against KV cache blocked strategies (exact & near-duplicate wording)
        proposed_strategy = str(data.get("repair_strategy") or "").strip()
        is_repeat_strat = self._is_strategy_repeated(proposed_strategy, avoid_strategies)
        if not proposed_strategy or is_repeat_strat:
            if is_repeat_strat:
                logger.warning(
                    f"RecoveryAgent detected repeated strategy '{proposed_strategy}'; "
                    "pivoting using KV-cache memory."
                )
                if transition_type == "same_error_repeated" or context.is_repeated_failure():
                    needs_replan = True
            proposed_strategy = playbook["guidance"]
            recovery_path = [s.model_dump() for s in deterministic_steps]
            fallback_applied = True

        if validated_error_type == ErrorType.SECURITY_VIOLATION and is_repeated:
            needs_replan = True

        target_agent = "planner_agent" if needs_replan else "coding_agent"

        llm_evidence = data.get("validation_evidence") or []
        merged_evidence = list(dict.fromkeys([*evidence, *[str(e) for e in llm_evidence if e]]))

        preserved_invariants = list(kv_cache.active_invariants)
        llm_verification = data.get("expected_verification") or []
        merged_verification = list(dict.fromkeys([
            *playbook["verification"],
            *preserved_invariants,
            *[str(v) for v in llm_verification if v],
        ]))

        next_instructions = str(data.get("next_agent_instructions") or "").strip()
        if not next_instructions:
            inv_note = (
                f" Preserve prior working fixes ({'; '.join(preserved_invariants)})."
                if preserved_invariants
                else ""
            )
            next_instructions = (
                f"Apply the {len(recovery_path)}-step recovery path for {validated_error_type.value} "
                f"targeted at {failing_line or 'the failing operation'}.{inv_note}"
            )

        strategy_tag = data.get("strategy_tag") or (
            "replan_recommended" if needs_replan else playbook["strategy_tag"]
        )
        diagnosis_text = data.get("diagnosis") or diagnosed_error_msg

        decision = RecoveryDecision.model_validate({
            "error_validated": error_validated,
            "validation_evidence": merged_evidence,
            "diagnosis": diagnosis_text,
            "error_type": validated_error_type.value,
            "root_cause": data.get("root_cause") or diagnosed_error_msg,
            "repair_strategy": proposed_strategy,
            "strategy_tag": strategy_tag,
            "recovery_path": recovery_path,
            "target_agent": target_agent,
            "next_agent_instructions": next_instructions,
            "avoid_strategies": avoid_strategies,
            "expected_verification": merged_verification,
            "failing_line": failing_line,
            "transition_type": transition_type,
            "strategy_relation": strategy_relation,
            "relation_evidence": relation_evidence,
            "preserved_invariants": preserved_invariants,
            "memory_summary": kv_cache.rolling_summary or None,
            "confidence": data.get("confidence", 0.9 if error_validated else 0.65),
            "needs_replan": needs_replan,
            "fallback_applied": fallback_applied,
        })

        # 7. Store current attempt's diagnosis, diff, and recovery path in KV cache
        kv_cache.record_entry(
            attempt=context.current_attempt,
            error_type=validated_error_type,
            error_signature=error_signature,
            error_message=diagnosed_error_msg,
            code=failing_code,
            diff_from_parent=latest_diff,
            diagnosis=diagnosis_text,
            repair_strategy=proposed_strategy,
            strategy_tag=strategy_tag,
            recovery_path_summary=decision.summarize_path(),
            strategy_relation=strategy_relation,
        )
        # Refresh memory_summary with the newly recorded entry for downstream consumers
        decision.memory_summary = kv_cache.rolling_summary

        return decision

    def _get_or_init_kv_cache(self, context: TaskContext) -> RecoveryKVCache:
        """
        Retrieves the active RecoveryKVCache for this task/session, or initializes a
        clean one (rehydrating from context.repair_history if needed).
        """
        if isinstance(context.recovery_memory, RecoveryKVCache):
            return context.recovery_memory

        # Fresh TaskContext with no prior repairs -> reset clean session cache via bounded store
        if not context.repair_history:
            cache = self.memory_store.reset(context.task_id)
            context.recovery_memory = cache
            return cache

        # Rehydrate from store or repair_history when resuming an ongoing task
        cache = self.memory_store.get_or_create(context.task_id)
        if not cache.attempt_order and context.repair_history:
            err_by_att = {e.attempt: e for e in context.error_history}
            code_by_ver = {c.version: c for c in context.code_versions}
            for rep in context.repair_history:
                cv = code_by_ver.get(rep.attempt)
                err = err_by_att.get(rep.attempt)
                sig = (
                    normalize_error_signature(rep.error_type, err.error_message)
                    if err and err.error_message
                    else normalize_error_signature(rep.error_type, rep.diagnosis)
                )
                cache.record_entry(
                    attempt=rep.attempt,
                    error_type=rep.error_type,
                    error_signature=sig,
                    error_message=err.error_message if err else rep.diagnosis,
                    code=cv.source_code if cv else "",
                    diff_from_parent=cv.diff_from_parent if cv else None,
                    diagnosis=rep.diagnosis,
                    repair_strategy=rep.repair_strategy,
                    strategy_tag="rehydrated",
                    recovery_path_summary=rep.patch_summary or rep.repair_strategy,
                )
        context.recovery_memory = cache
        return cache

    async def _query_llm(self, prompt: str, system_prompt: str) -> tuple[Dict[str, Any], bool]:
        """Queries the configured LLM provider with resilient JSON extraction."""
        try:
            resp = await self.llm.complete_structured(
                prompt=prompt,
                system_prompt=system_prompt,
            )
        except Exception as exc:
            logger.error(f"RecoveryAgent LLM call failed: {exc}")
            return {}, True

        data = resp.structured if isinstance(resp.structured, dict) else {}
        if not data or ("raw_output" in data and "diagnosis" not in data):
            raw_candidate = data.get("raw_output") or resp.content or ""
            extracted = extract_structured_from_raw(raw_candidate)
            if extracted:
                data = {**data, **extracted}

        return data, False

    @staticmethod
    def _extract_expected_outputs(plan: Optional[Dict[str, Any]]) -> List[str]:
        if not isinstance(plan, dict):
            return []
        outputs = []
        for item in plan.get("expected_outputs", []) or []:
            if isinstance(item, dict) and item.get("name"):
                outputs.append(str(item["name"]))
            elif isinstance(item, str) and item.strip():
                outputs.append(item.strip())
        return outputs

    @staticmethod
    def _with_line_numbers(code: str) -> str:
        if not code:
            return ""
        return "\n".join(f"{idx}: {line}" for idx, line in enumerate(code.splitlines(), start=1))

    @staticmethod
    def _is_strategy_repeated(proposed: str, avoid_strategies: List[str]) -> bool:
        """Detects both exact and near-duplicate rewordings of previously failed strategies."""
        clean = (proposed or "").strip().lower()
        if not clean or not avoid_strategies:
            return False
        stopwords = {"the", "a", "an", "to", "of", "and", "or", "in", "on", "for", "with", "by"}

        def _tokens(text: str) -> Set[str]:
            words = set(re.findall(r"[a-z0-9_]+", text.lower()))
            return words - stopwords or words

        prop_tokens = _tokens(clean)
        for prev in avoid_strategies:
            prev_clean = prev.strip().lower()
            if clean == prev_clean:
                return True
            prev_tokens = _tokens(prev_clean)
            if prop_tokens and prev_tokens:
                jaccard = len(prop_tokens & prev_tokens) / len(prop_tokens | prev_tokens)
                if jaccard >= 0.75:
                    return True
        return False
