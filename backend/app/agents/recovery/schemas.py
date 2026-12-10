"""Pydantic Schemas for Error-Validating & Path-Planning Recovery Agent."""
from typing import List, Optional
from pydantic import BaseModel, Field, field_validator

from app.schemas.enums import ErrorType


class RecoveryStep(BaseModel):
    """Single actionable step in a targeted recovery path for the next agent."""

    step: int = Field(..., ge=1, description="1-based ordered step index")
    action: str = Field(..., description="Specific corrective action for the next agent")
    target: Optional[str] = Field(
        default=None,
        description="Targeted symbol, file, line, or deliverable (e.g. df['Revenue'], line 12, sales_chart.png)",
    )
    rationale: Optional[str] = Field(
        default=None,
        description="Why this step resolves the validated failure",
    )


class RecoveryDecision(BaseModel):
    """
    Validated error diagnosis and targeted recovery fix plan produced by the Recovery Agent.
    The Recovery Agent does NOT rewrite code directly; instead, it validates the error
    and hands an actionable recovery path to the next agent (CodingAgent or PlannerAgent).
    """

    error_validated: bool = Field(
        default=True,
        description="Whether the error class and root cause were verified against runtime/AST/validation evidence",
    )
    validation_evidence: List[str] = Field(
        default_factory=list,
        description="Concrete runtime, AST, or semantic validation facts confirming the failure",
    )
    diagnosis: str = Field(..., description="Validated root-cause diagnosis of the runtime or semantic failure")
    error_type: ErrorType = Field(..., description="Verified error category from the taxonomy")
    root_cause: Optional[str] = Field(
        default=None,
        description="Concise technical root cause summary",
    )
    repair_strategy: str = Field(..., description="Targeted remediation strategy for the next agent")
    strategy_tag: Optional[str] = Field(
        default=None,
        description="Identifier of the targeted remediation pattern selected",
    )
    recovery_path: List[RecoveryStep] = Field(
        default_factory=list,
        description="Ordered, targeted step-by-step fix plan for the next agent to implement",
    )
    target_agent: str = Field(
        default="coding_agent",
        description="Next agent responsible for implementing the recovery path ('coding_agent' or 'planner_agent')",
    )
    next_agent_instructions: str = Field(
        default="",
        description="Formatted, unambiguous fix plan instructions passed to the next agent",
    )
    avoid_strategies: List[str] = Field(
        default_factory=list,
        description="Previously attempted strategies that failed and must NOT be repeated",
    )
    expected_verification: List[str] = Field(
        default_factory=list,
        description="Post-fix conditions the corrected code must satisfy",
    )
    failing_line: Optional[str] = Field(
        default=None,
        description="Extracted failing source line if identified",
    )
    transition_type: Optional[str] = Field(
        default=None,
        description="KV-cache transition classification: first_failure, same_error_repeated, or new_error_after_code_change",
    )
    strategy_relation: Optional[str] = Field(
        default=None,
        description="Causal assessment: initial, unresolved_same_error, caused_by_previous_strategy, or independent_new_error",
    )
    relation_evidence: List[str] = Field(
        default_factory=list,
        description="Evidence explaining whether the prior recovery strategy caused the current failure",
    )
    preserved_invariants: List[str] = Field(
        default_factory=list,
        description="Working fixes from earlier attempts that MUST be preserved while applying this fix plan",
    )
    memory_summary: Optional[str] = Field(
        default=None,
        description="Compressed progressive summary from RecoveryKVCache across prior attempts",
    )
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    needs_replan: bool = False
    fallback_applied: bool = Field(
        default=False,
        description="True when deterministic recovery path heuristics supplemented or replaced LLM output",
    )

    @field_validator("error_type", mode="before")
    @classmethod
    def normalize_error_type(cls, v):
        if isinstance(v, ErrorType):
            return v
        if isinstance(v, str):
            clean = v.strip().upper().replace(" ", "_").replace("-", "_")
            try:
                return ErrorType(clean)
            except ValueError:
                pass
            for member in ErrorType:
                if member.value in clean or clean in member.value:
                    return member
        return ErrorType.UNKNOWN_ERROR

    @field_validator("needs_replan", "error_validated", "fallback_applied", mode="before")
    @classmethod
    def parse_bool(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            clean = v.strip().lower()
            if clean in {"false", "0", "no", "n", "off", "", "none", "null"}:
                return False
            if clean in {"true", "1", "yes", "y", "on"}:
                return True
        return bool(v)

    @field_validator("confidence", mode="before")
    @classmethod
    def normalize_confidence(cls, v):
        try:
            if isinstance(v, str):
                v = v.strip().rstrip("%").strip()
            val = float(v)
            if val > 1.0:
                val = val / 100.0
            return max(0.0, min(1.0, val))
        except (ValueError, TypeError):
            return 0.85

    @field_validator("recovery_path", mode="before")
    @classmethod
    def normalize_recovery_path(cls, v):
        if not v:
            return []
        if isinstance(v, str):
            clean = v.strip()
            return [RecoveryStep(step=1, action=clean)] if clean else []
        if isinstance(v, dict):
            v = [v]
        normalized = []
        if isinstance(v, list):
            for item in v:
                next_idx = len(normalized) + 1
                if isinstance(item, RecoveryStep):
                    normalized.append(item)
                elif isinstance(item, dict):
                    action = str(
                        item.get("action")
                        or item.get("step_description")
                        or item.get("description")
                        or ""
                    ).strip()
                    if not action:
                        continue
                    raw_step = item.get("step", next_idx)
                    try:
                        step_num = int(raw_step)
                        if step_num < 1:
                            step_num = next_idx
                    except (ValueError, TypeError):
                        step_num = next_idx
                    target = item.get("target")
                    rationale = item.get("rationale")
                    normalized.append(RecoveryStep(
                        step=step_num,
                        action=action,
                        target=str(target).strip() if target is not None else None,
                        rationale=str(rationale).strip() if rationale is not None else None,
                    ))
                elif isinstance(item, str) and item.strip():
                    normalized.append(RecoveryStep(step=next_idx, action=item.strip()))
        return normalized

    @field_validator("validation_evidence", "avoid_strategies", "expected_verification", "preserved_invariants", "relation_evidence", mode="before")
    @classmethod
    def normalize_str_list(cls, v):
        if v is None:
            return []
        if isinstance(v, list):
            return [str(i).strip() for i in v if i is not None and str(i).strip()]
        if isinstance(v, dict):
            return [str(val).strip() for val in v.values() if val is not None and str(val).strip()]
        if isinstance(v, str) and v.strip():
            return [v.strip()]
        return []

    def summarize_path(self) -> str:
        """Concise human-readable summary of the recovery path for DB/UI logging."""
        if not self.recovery_path:
            return self.repair_strategy
        steps_str = " -> ".join(f"[{s.step}] {s.action}" for s in self.recovery_path)
        return f"Target: {self.target_agent} | {steps_str}"[:500]

    def format_for_next_agent(self, failing_code: str = "") -> str:
        """
        Formats the validated error diagnosis and targeted recovery path into
        structured instructions consumed by CodingAgent or PlannerAgent.
        """
        lines = [
            "=== RECOVERY_FIX_PLAN (Generated by Recovery Agent) ===",
            f"Validated Error Type: {self.error_type.value} (validated={self.error_validated})",
            f"Diagnosis: {self.diagnosis}",
            f"Root Cause: {self.root_cause or self.diagnosis}",
            f"Repair Strategy: {self.repair_strategy}",
        ]
        if self.failing_line:
            lines.append(f"Failing Line: {self.failing_line}")
        if self.validation_evidence:
            lines.append("Validation Evidence:")
            for ev in self.validation_evidence:
                lines.append(f"  - {ev}")
        if self.recovery_path:
            lines.append("Targeted Recovery Path (Execute these steps in order):")
            for step in self.recovery_path:
                target_part = f" [Target: {step.target}]" if step.target else ""
                rationale_part = f" (Why: {step.rationale})" if step.rationale else ""
                lines.append(f"  {step.step}. {step.action}{target_part}{rationale_part}")
        if self.avoid_strategies:
            lines.append("DO NOT REPEAT these previously failed strategies:")
            for strat in self.avoid_strategies:
                lines.append(f"  - {strat}")
        if self.strategy_relation:
            lines.append(f"Strategy Relation to Previous Attempt: {self.strategy_relation}")
        if self.relation_evidence:
            lines.append("Causal Relation Analysis:")
            for rel in self.relation_evidence:
                lines.append(f"  - {rel}")
        if self.preserved_invariants:
            lines.append("PRESERVE THESE PRIOR WORKING FIXES (Do NOT undo/regress them):")
            for inv in self.preserved_invariants:
                lines.append(f"  - {inv}")
        if self.memory_summary:
            lines.append("Prior Attempt Context Summary (KV Cache):")
            lines.append(self.memory_summary)
        if self.expected_verification:
            lines.append("Post-Fix Verification Requirements:")
            for req in self.expected_verification:
                lines.append(f"  - {req}")
        if self.next_agent_instructions:
            lines.append(f"Additional Guidance: {self.next_agent_instructions}")
        if failing_code:
            lines.append("Previous Failing Code (for surgical reference — preserve working parts):")
            lines.append(failing_code)
        return "\n".join(lines)
