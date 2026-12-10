"""Unit Tests for Error-Validating & Recovery-Path-Planning RecoveryAgent."""
import json
import pytest

from app.agents.master.context import (
    ErrorRecord,
    ExecutionRecord,
    RepairRecord,
    TaskContext,
    ValidationRecord,
)
from app.agents.recovery.agent import RecoveryAgent
from app.agents.recovery.schemas import RecoveryDecision
from app.agents.recovery.strategies import (
    build_targeted_recovery_path,
    get_remediation_guidance,
    validate_error_evidence,
)
from app.llm.base import BaseLLMProvider, LLMResponse
from app.schemas.enums import ErrorType, NetworkPolicy


class StubLLMProvider(BaseLLMProvider):
    """Configurable test LLM stub for deterministic recovery tests."""

    def __init__(self, responses=None, raise_error: bool = False):
        self.responses = list(responses or [])
        self.raise_error = raise_error
        self.calls = []

    async def complete(self, prompt, system_prompt=None, temperature=0.2, max_tokens=4096):
        return await self.complete_structured(prompt, system_prompt=system_prompt)

    async def complete_structured(self, prompt, schema=None, system_prompt=None, temperature=0.1):
        self.calls.append({"prompt": prompt, "system_prompt": system_prompt})
        if self.raise_error:
            raise RuntimeError("Simulated LLM outage")
        if self.responses:
            item = self.responses.pop(0)
            if isinstance(item, LLMResponse):
                return item
            return LLMResponse(content=json.dumps(item), structured=item, model="stub")
        return LLMResponse(content="{}", structured={}, model="stub")


def test_remediation_playbook_covers_taxonomy():
    """Verify distinct primary/repeated guidance and verification checks across taxonomy."""
    for err_type in [
        ErrorType.SYNTAX_ERROR,
        ErrorType.KEY_ERROR,
        ErrorType.IMPORT_ERROR,
        ErrorType.TIMEOUT,
        ErrorType.MEMORY_LIMIT,
        ErrorType.FILE_ERROR,
        ErrorType.OUTPUT_ERROR,
        ErrorType.SECURITY_VIOLATION,
    ]:
        primary = get_remediation_guidance(err_type, is_repeated=False)
        repeated = get_remediation_guidance(err_type, is_repeated=True)
        assert primary["strategy_tag"]
        assert primary["guidance"]
        assert primary["verification"]
        assert repeated["guidance"]
        assert primary["guidance"] != repeated["guidance"]


def test_validate_error_evidence_confirms_ast_syntax_error():
    """Verify validate_error_evidence directly confirms SyntaxError via AST and locates line."""
    broken = "import pandas as pd\nprint('hello'\n"
    err_type, validated, evidence, failing_line = validate_error_evidence(
        failing_code=broken,
        latest_exec=ExecutionRecord(
            attempt=1, exit_code=1, stdout="", stderr="SyntaxError: '(' was never closed",
            duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
        ),
        latest_error=ErrorRecord(
            attempt=1, error_type=ErrorType.UNKNOWN_ERROR, error_message="unknown", traceback_clean=""
        ),
        latest_val=None,
    )
    assert err_type == ErrorType.SYNTAX_ERROR
    assert validated is True
    assert any("AST verification" in ev for ev in evidence)
    assert failing_line == "print('hello'"


def test_validate_error_evidence_confirms_security_violation():
    """Verify validate_error_evidence confirms static AST security violations."""
    unsafe = "import subprocess\nsubprocess.run(['ls'])\n"
    err_type, validated, evidence, _ = validate_error_evidence(
        failing_code=unsafe,
        latest_exec=None,
        latest_error=None,
        latest_val=None,
        network_policy=NetworkPolicy.DISABLED,
    )
    assert err_type == ErrorType.SECURITY_VIOLATION
    assert validated is True
    assert any("Security policy confirmed" in ev for ev in evidence)


def test_validate_error_evidence_confirms_false_success():
    """Verify validate_error_evidence confirms OUTPUT_ERROR on False Success."""
    code = "print('finished without saving chart')\n"
    exec_rec = ExecutionRecord(
        attempt=1, exit_code=0, stdout="finished", stderr="",
        duration_ms=20, cpu_usage_pct=0.1, memory_usage_mb=20, artifacts=[],
    )
    val_rec = ValidationRecord(
        attempt=1, passed=False, score=0.2, checks=[],
        failures=["Required deliverable 'sales_chart.png' was not produced."],
        explanation="FALSE SUCCESS DETECTED", is_false_success=True,
    )
    err_type, validated, evidence, _ = validate_error_evidence(
        failing_code=code, latest_exec=exec_rec, latest_error=None, latest_val=val_rec
    )
    assert err_type == ErrorType.OUTPUT_ERROR
    assert validated is True
    assert any("False Success" in ev for ev in evidence)


def test_targeted_recovery_path_builders():
    """Verify targeted fix paths contain error-specific symbols, targets, and steps."""
    key_steps = build_targeted_recovery_path(
        ErrorType.KEY_ERROR,
        error_message="KeyError: 'Total_Revenue_Amount'",
        failing_line="total = df['Total_Revenue_Amount'].sum()",
        expected_outputs=["sales_chart.png"],
    )
    assert len(key_steps) >= 2
    assert any("Total_Revenue_Amount" in (s.rationale or "") or "Total_Revenue_Amount" in (s.target or "") for s in key_steps)

    out_steps = build_targeted_recovery_path(
        ErrorType.OUTPUT_ERROR,
        expected_outputs=["sales_chart.png"],
        validation_failures=["Execution stdout does not show numerical results"],
    )
    assert len(out_steps) == 3
    assert any("sales_chart.png" in (s.target or "") for s in out_steps)


@pytest.mark.asyncio
async def test_recovery_agent_plans_path_without_modifying_code():
    """Verify RecoveryAgent validates errors and emits a fix plan without editing code."""
    stub = StubLLMProvider(responses=[{
        "error_validated": True,
        "diagnosis": "DataFrame column 'Total_Revenue_Amount' does not exist in CSV.",
        "error_type": "KEY_ERROR",
        "root_cause": "Hardcoded PascalCase column name against lowercase CSV header.",
        "repair_strategy": "Normalize headers and resolve revenue column dynamically.",
        "recovery_path": [
            {"step": 1, "action": "Strip and lowercase df.columns", "target": "df.columns"},
            {"step": 2, "action": "Resolve revenue column dynamically", "target": "df['Total_Revenue_Amount']"},
        ],
        "next_agent_instructions": "Update column lookup in CodingAgent without altering plotting layout.",
        "confidence": 0.94,
        "needs_replan": False,
    }])
    agent = RecoveryAgent(llm_provider=stub)

    failing_code = (
        "import pandas as pd\n"
        "df = pd.read_csv('sales.csv')\n"
        "total = df['Total_Revenue_Amount'].sum()\n"
    )
    ctx = TaskContext(
        task_id="plan_only_1",
        prompt="Analyze sales.csv and generate sales_chart.png",
        plan={"expected_outputs": [{"name": "sales_chart.png", "required": True}]},
    )
    ctx.add_code_version(failing_code)
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="",
        stderr="KeyError: 'Total_Revenue_Amount'",
        duration_ms=50, cpu_usage_pct=0.1, memory_usage_mb=20, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(
        attempt=1, error_type=ErrorType.KEY_ERROR,
        error_message="KeyError: 'Total_Revenue_Amount'",
        traceback_clean="KeyError: 'Total_Revenue_Amount'",
        failing_line="total = df['Total_Revenue_Amount'].sum()",
    ))

    decision = await agent.validate_and_plan_recovery(ctx)
    assert isinstance(decision, RecoveryDecision)
    assert not hasattr(decision, "modified_code")
    assert decision.error_validated is True
    assert decision.error_type == ErrorType.KEY_ERROR
    assert decision.target_agent == "coding_agent"
    assert len(decision.recovery_path) == 2

    formatted = decision.format_for_next_agent(failing_code)
    assert "RECOVERY_FIX_PLAN" in formatted
    assert "Strip and lowercase df.columns" in formatted
    assert failing_code in formatted


@pytest.mark.asyncio
async def test_trajectory_aligns_by_attempt_and_tracks_avoid_strategies():
    """Verify attempt alignment and avoid_strategies extraction across uneven history."""
    stub = StubLLMProvider(responses=[{
        "diagnosis": "Dynamic lookup still failed",
        "error_type": "KEY_ERROR",
        "repair_strategy": "Inspect df.select_dtypes for numeric column",
        "recovery_path": [{"step": 1, "action": "Use select_dtypes(include='number')", "target": "df"}],
        "confidence": 0.9,
        "needs_replan": False,
    }])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(
        task_id="traj_1",
        prompt="Plot sales_chart.png",
        plan={"expected_outputs": [{"name": "sales_chart.png", "required": True}]},
        files_available=["sales.csv"],
    )
    ctx.add_code_version("print('v1')", dependencies=["pandas"], modification_reason="Initial")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=0, stdout="ok", stderr="", duration_ms=100, cpu_usage_pct=0.1, memory_usage_mb=20, artifacts=[]
    ))
    ctx.record_validation(ValidationRecord(
        attempt=1, passed=False, score=0.2, checks=[], failures=["Missing sales_chart.png"],
        explanation="FALSE SUCCESS DETECTED", is_false_success=True,
    ))
    ctx.record_error(ErrorRecord(
        attempt=1, error_type=ErrorType.OUTPUT_ERROR, error_message="Missing sales_chart.png", traceback_clean=""
    ))
    ctx.record_repair(RepairRecord(
        attempt=1, diagnosis="Missing savefig", error_type=ErrorType.OUTPUT_ERROR,
        repair_strategy="Add plt.savefig", confidence=0.9, needs_replan=False,
    ))

    ctx.current_attempt = 2
    ctx.add_code_version("import pandas as pd\ndf = pd.read_csv('sales.csv')\ndf['MissingCol'].sum()\n", modification_reason="Retry")
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=1, stdout="", stderr="KeyError: 'MissingCol'", duration_ms=120, cpu_usage_pct=0.1, memory_usage_mb=25, artifacts=[]
    ))
    ctx.record_error(ErrorRecord(
        attempt=2, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'MissingCol'", traceback_clean="KeyError: 'MissingCol'",
        failing_line="df['MissingCol'].sum()",
    ))

    decision = await agent.diagnose_and_repair(ctx)
    assert decision.transition_type == "new_error_after_code_change"
    assert any("Add plt.savefig" in inv for inv in decision.preserved_invariants)

    sent_payload = json.loads(stub.calls[0]["prompt"])
    assert len(sent_payload["history_trajectory"]) == 2
    assert sent_payload["history_trajectory"][0]["is_false_success"] is True
    assert sent_payload["history_trajectory"][1]["error_type"] == "KEY_ERROR"
    assert sent_payload["cache_prefix"]["available_files"] == ["sales.csv"]


@pytest.mark.asyncio
async def test_recovery_anti_loop_rejects_repeated_strategy_and_escalates_replan():
    """Verify repeated strategy on consecutive identical errors escalates to planner_agent."""
    repeated_strat = "Lowercase column names"
    stub = StubLLMProvider(responses=[{
        "diagnosis": "KeyError again",
        "error_type": "KEY_ERROR",
        "repair_strategy": repeated_strat,
        "recovery_path": [{"step": 1, "action": "Lowercase columns"}],
        "confidence": 0.7,
        "needs_replan": False,
    }])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(task_id="loop_1", prompt="Compute revenue")
    ctx.add_code_version("df['Revenue'].sum()\n")
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean=""))
    ctx.record_repair(RepairRecord(
        attempt=1, diagnosis="Case mismatch", error_type=ErrorType.KEY_ERROR,
        repair_strategy=repeated_strat, confidence=0.8, needs_replan=False,
    ))
    ctx.current_attempt = 2
    ctx.add_code_version("df['revenue'].sum()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=1, stdout="", stderr="KeyError: 'Revenue'", duration_ms=10,
        cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[]
    ))
    ctx.record_error(ErrorRecord(attempt=2, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean=""))

    decision = await agent.diagnose_and_repair(ctx)
    assert decision.needs_replan is True
    assert decision.target_agent == "planner_agent"
    assert decision.fallback_applied is True
    assert decision.repair_strategy != repeated_strat


@pytest.mark.asyncio
async def test_recovery_handles_llm_outage_with_deterministic_recovery_path():
    """Verify LLM exception falls back cleanly to deterministic recovery path."""
    stub = StubLLMProvider(raise_error=True)
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(
        task_id="outage_1",
        prompt="Generate sales_chart.png",
        plan={"expected_outputs": [{"name": "sales_chart.png", "required": True}]},
    )
    ctx.add_code_version("import matplotlib.pyplot as plt\nplt.plot([1, 2], [3, 4])\nplt.show()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=0, stdout="done", stderr="", duration_ms=50,
        cpu_usage_pct=0.1, memory_usage_mb=20, artifacts=[]
    ))
    ctx.record_validation(ValidationRecord(
        attempt=1, passed=False, score=0.2, checks=[],
        failures=["Required deliverable 'sales_chart.png' was not produced."],
        explanation="FALSE SUCCESS DETECTED", is_false_success=True,
    ))
    ctx.record_error(ErrorRecord(
        attempt=1, error_type=ErrorType.OUTPUT_ERROR, error_message="Missing sales_chart.png", traceback_clean=""
    ))

    decision = await agent.diagnose_and_repair(ctx)
    assert decision.fallback_applied is True
    assert decision.error_validated is True
    assert decision.error_type == ErrorType.OUTPUT_ERROR
    assert len(decision.recovery_path) >= 2
    assert any("sales_chart.png" in (s.target or "") for s in decision.recovery_path)


@pytest.mark.asyncio
async def test_recovery_extracts_json_from_markdown_wrapped_llm_response():
    """Verify RecoveryAgent parses markdown-wrapped JSON when structured parsing failed."""
    wrapped_json = (
        "Here is the validated diagnosis:\n"
        "```json\n"
        '{"diagnosis": "Undefined variable tmp", "error_type": "NAME_ERROR", '
        '"repair_strategy": "Initialize tmp before use", '
        '"recovery_path": [{"step": 1, "action": "Initialize tmp = 0", "target": "tmp"}], '
        '"confidence": 0.92, "needs_replan": false}\n'
        "```"
    )
    stub = StubLLMProvider(responses=[
        LLMResponse(content=wrapped_json, structured={"raw_output": wrapped_json}, model="stub")
    ])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(task_id="raw_1", prompt="Print variable")
    ctx.add_code_version("print(tmp)\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="NameError: name 'tmp' is not defined", duration_ms=10,
        cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[]
    ))
    ctx.record_error(ErrorRecord(
        attempt=1, error_type=ErrorType.NAME_ERROR, error_message="NameError: name 'tmp' is not defined", traceback_clean=""
    ))

    decision = await agent.diagnose_and_repair(ctx)
    assert decision.error_type == ErrorType.NAME_ERROR
    assert decision.repair_strategy == "Initialize tmp before use"
    assert len(decision.recovery_path) == 1
    assert decision.recovery_path[0].action == "Initialize tmp = 0"


@pytest.mark.asyncio
async def test_kv_cache_preserves_invariants_when_different_error_occurs():
    """
    Context Engineering Scenario 1:
    Attempt 1 fails with KEY_ERROR -> cached fix plan.
    Attempt 2 changes code -> KEY_ERROR resolved, new OUTPUT_ERROR appears.
    Verify KV cache summarizes Attempt 1 + code diff and promotes KEY_ERROR fix to invariants.
    """
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "Revenue column casing mismatch",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Normalize df.columns to lowercase",
            "recovery_path": [{"step": 1, "action": "Lowercase df.columns", "target": "df.columns"}],
            "confidence": 0.95,
            "needs_replan": False,
        },
        {
            "diagnosis": "Chart file sales_chart.png was not saved",
            "error_type": "OUTPUT_ERROR",
            "repair_strategy": "Add plt.savefig('sales_chart.png')",
            "recovery_path": [{"step": 1, "action": "Save figure to sales_chart.png", "target": "sales_chart.png"}],
            "confidence": 0.96,
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(
        task_id="kv_diff_err",
        prompt="Analyze sales.csv and save sales_chart.png",
        plan={"goal": "Analyze sales", "expected_outputs": [{"name": "sales_chart.png", "required": True}]},
    )
    # Attempt 1: KeyError
    ctx.add_code_version("import pandas as pd\ndf = pd.read_csv('sales.csv')\nprint(df['Revenue'].sum())\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'Revenue'",
        duration_ms=40, cpu_usage_pct=0.1, memory_usage_mb=20, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(
        attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean="",
    ))

    dec1 = await agent.diagnose_and_repair(ctx)
    assert dec1.transition_type == "first_failure"
    assert dec1.preserved_invariants == []

    # Attempt 2: CodingAgent changed code (resolved KeyError), now False Success (OUTPUT_ERROR)
    ctx.current_attempt = 2
    ctx.add_code_version(
        "import pandas as pd\ndf = pd.read_csv('sales.csv')\ndf.columns = [c.lower() for c in df.columns]\nprint(df['revenue'].sum())\n",
        agent="coding_agent",
        modification_reason="Applied Recovery Path (KEY_ERROR)",
    )
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=0, stdout="3700", stderr="",
        duration_ms=45, cpu_usage_pct=0.1, memory_usage_mb=22, artifacts=[],
    ))
    ctx.record_validation(ValidationRecord(
        attempt=2, passed=False, score=0.4, checks=[],
        failures=["Required deliverable 'sales_chart.png' was not produced."],
        explanation="FALSE SUCCESS DETECTED", is_false_success=True,
    ))
    ctx.record_error(ErrorRecord(
        attempt=2, error_type=ErrorType.OUTPUT_ERROR, error_message="Missing sales_chart.png", traceback_clean="",
    ))

    dec2 = await agent.diagnose_and_repair(ctx)
    assert dec2.transition_type == "new_error_after_code_change"
    assert len(dec2.preserved_invariants) == 1
    assert "KEY_ERROR" in dec2.preserved_invariants[0]
    assert "Normalize df.columns to lowercase" in dec2.preserved_invariants[0]
    assert "Attempt 1" in (dec2.memory_summary or "")
    assert "Attempt 2" in (dec2.memory_summary or "")

    # Verify prompt sent to LLM had prefix stability + KV memory context
    p1 = json.loads(stub.calls[0]["prompt"])
    p2 = json.loads(stub.calls[1]["prompt"])
    assert p1["cache_prefix"] == p2["cache_prefix"]
    assert p2["kv_memory_context"]["transition_type"] == "new_error_after_code_change"
    assert "df.columns = [c.lower()" in p2["kv_memory_context"]["latest_code_change_diff"]
    assert "PRESERVE THESE PRIOR WORKING FIXES" in dec2.format_for_next_agent()


@pytest.mark.asyncio
async def test_kv_cache_blocks_strategy_when_same_error_repeats():
    """
    Context Engineering Scenario 2:
    Attempt 1 fails with KEY_ERROR -> Strategy A.
    Attempt 2 changes code, still fails with same KEY_ERROR -> KV cache blocks Strategy A
    and feeds same_error_prior_hits into Attempt 2 recovery planning.
    """
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "Column casing mismatch",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Lowercase column names",
            "recovery_path": [{"step": 1, "action": "Lowercase df.columns"}],
            "confidence": 0.9,
            "needs_replan": False,
        },
        {
            "diagnosis": "Column name differs completely from 'revenue'",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Inspect df.select_dtypes(include='number') dynamically",
            "recovery_path": [{"step": 1, "action": "Pick numeric column dynamically", "target": "df"}],
            "confidence": 0.92,
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(task_id="kv_same_err", prompt="Sum revenue")
    ctx.add_code_version("import pandas as pd\ndf = pd.read_csv('sales.csv')\nprint(df['Revenue'].sum())\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'Revenue'",
        duration_ms=20, cpu_usage_pct=0.1, memory_usage_mb=15, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean=""))

    await agent.diagnose_and_repair(ctx)

    ctx.current_attempt = 2
    ctx.add_code_version("import pandas as pd\ndf = pd.read_csv('sales.csv')\nprint(df['revenue'].sum())\n")
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=1, stdout="", stderr="KeyError: 'revenue'",
        duration_ms=20, cpu_usage_pct=0.1, memory_usage_mb=15, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=2, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'revenue'", traceback_clean=""))

    dec2 = await agent.diagnose_and_repair(ctx)
    assert dec2.transition_type == "same_error_repeated"
    assert "Lowercase column names" in dec2.avoid_strategies
    assert dec2.repair_strategy == "Inspect df.select_dtypes(include='number') dynamically"

    p2 = json.loads(stub.calls[1]["prompt"])
    assert p2["kv_memory_context"]["transition_type"] == "same_error_repeated"
    assert len(p2["kv_memory_context"]["same_error_prior_hits"]) == 1
    assert "Lowercase column names" in p2["kv_memory_context"]["blocked_strategies"]


@pytest.mark.asyncio
async def test_kv_cache_distinguishes_different_key_errors_and_catches_aba_recurrence():
    """
    Bug 1 regression test:
    - KeyError: 'a' -> KeyError: 'b' MUST be 'new_error_after_code_change' (preserving 'a' fix).
    - KeyError: 'a' -> KeyError: 'b' -> KeyError: 'a' MUST catch 'A -> B -> A' as 'same_error_repeated'.
    """
    from app.agents.recovery.memory import RecoveryMemoryStore

    store = RecoveryMemoryStore()
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "Missing col a",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Resolve column a dynamically",
            "recovery_path": [{"step": 1, "action": "Resolve a"}],
            "needs_replan": False,
        },
        {
            "diagnosis": "Missing col b",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Resolve column b dynamically",
            "recovery_path": [{"step": 1, "action": "Resolve b"}],
            "needs_replan": False,
        },
        {
            "diagnosis": "Col a broke again",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Switch to schema-wide column mapping",
            "recovery_path": [{"step": 1, "action": "Map all columns once"}],
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub, memory_store=store)

    ctx = TaskContext(task_id="aba_1", prompt="Analyze data")
    ctx.add_code_version("df['a'].sum()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'a'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'a'", traceback_clean=""))

    dec1 = await agent.diagnose_and_repair(ctx)
    assert dec1.transition_type == "first_failure"

    # Attempt 2: different KeyError ('b')
    ctx.current_attempt = 2
    ctx.add_code_version("resolve(df, 'a')\ndf['b'].sum()\n", agent="coding_agent")
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=1, stdout="", stderr="KeyError: 'b'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=2, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'b'", traceback_clean=""))

    dec2 = await agent.diagnose_and_repair(ctx)
    assert dec2.transition_type == "new_error_after_code_change"
    assert "Resolve column a dynamically" not in dec2.avoid_strategies
    assert any("Resolve column a dynamically" in inv for inv in dec2.preserved_invariants)

    # Attempt 3: KeyError 'a' returns (A -> B -> A)
    ctx.current_attempt = 3
    ctx.add_code_version("df['a'].sum()\nresolve(df, 'b')\n", agent="coding_agent")
    ctx.record_execution(ExecutionRecord(
        attempt=3, exit_code=1, stdout="", stderr="KeyError: 'a'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=3, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'a'", traceback_clean=""))

    dec3 = await agent.diagnose_and_repair(ctx)
    assert dec3.transition_type == "same_error_repeated"
    assert "Resolve column a dynamically" in dec3.avoid_strategies


@pytest.mark.asyncio
async def test_kv_cache_pairs_plan_with_resulting_code_change():
    """
    Bug 2 regression test:
    Attempt 1 plan must be paired with the code diff produced in response to Attempt 1
    (which arrives with Attempt 2), not the pre-Attempt-1 diff.
    """
    from app.agents.recovery.memory import RecoveryMemoryStore

    store = RecoveryMemoryStore()
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "KeyError on Revenue",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Normalize columns",
            "recovery_path": [{"step": 1, "action": "Lowercase columns"}],
            "needs_replan": False,
        },
        {
            "diagnosis": "Missing chart",
            "error_type": "OUTPUT_ERROR",
            "repair_strategy": "Save chart",
            "recovery_path": [{"step": 1, "action": "Call plt.savefig"}],
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub, memory_store=store)

    ctx = TaskContext(task_id="diff_pair_1", prompt="Save chart")
    ctx.add_code_version("print(df['Revenue'].sum())\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'Revenue'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean=""))

    await agent.diagnose_and_repair(ctx)
    snap1 = ctx.recovery_memory.get_summary_snapshot()
    assert snap1["entries"][0]["diff_summary"] == "Pending next code generation."

    # CodingAgent applies Attempt 1's plan -> Attempt 2 code has diff_from_parent
    ctx.current_attempt = 2
    ctx.add_code_version("df.columns = [c.lower() for c in df.columns]\nprint(df['revenue'].sum())\n", agent="coding_agent")
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=0, stdout="100", stderr="",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_validation(ValidationRecord(
        attempt=2, passed=False, score=0.4, checks=[],
        failures=["Missing sales_chart.png"], explanation="FALSE SUCCESS DETECTED", is_false_success=True,
    ))
    ctx.record_error(ErrorRecord(attempt=2, error_type=ErrorType.OUTPUT_ERROR, error_message="Missing sales_chart.png", traceback_clean=""))

    await agent.diagnose_and_repair(ctx)
    snap2 = ctx.recovery_memory.get_summary_snapshot()
    # Attempt 1 entry now holds the response diff from Attempt 2!
    assert "df.columns = [c.lower()" in snap2["entries"][0]["diff_summary"]
    assert snap2["entries"][1]["diff_summary"] == "Pending next code generation."


@pytest.mark.asyncio
async def test_malformed_llm_outputs_parsed_safely_without_crashing():
    """
    Bug 3 regression test:
    'step': 'one', 'step': 0, 'needs_replan': 'false', single string recovery_path,
    and empty-action dicts must never crash or treat 'false' as True.
    """
    dec = RecoveryDecision.model_validate({
        "diagnosis": "Badly typed LLM output",
        "error_type": "VALUE_ERROR",
        "repair_strategy": "Coerce strings",
        "recovery_path": [
            {"step": "one", "action": "First action"},
            {"step": 0, "action": "Second action"},
            {"step": 3, "action": "   "},
        ],
        "validation_evidence": "Single evidence sentence",
        "confidence": "92%",
        "needs_replan": "false",
    })
    assert dec.needs_replan is False
    assert dec.confidence == 0.92
    assert len(dec.recovery_path) == 2
    assert dec.recovery_path[0].step == 1
    assert dec.recovery_path[1].step == 2
    assert dec.validation_evidence == ["Single evidence sentence"]

    # Single-string recovery_path must NOT split into individual characters
    dec_str = RecoveryDecision.model_validate({
        "diagnosis": "String path",
        "error_type": "NAME_ERROR",
        "repair_strategy": "Init var",
        "recovery_path": "Initialize x = 0 before loop",
        "needs_replan": "no",
    })
    assert dec_str.needs_replan is False
    assert len(dec_str.recovery_path) == 1
    assert dec_str.recovery_path[0].action == "Initialize x = 0 before loop"

    # Empty-action recovery_path in RecoveryAgent must fall back to deterministic steps
    stub = StubLLMProvider(responses=[{
        "diagnosis": "Empty action list",
        "error_type": "KEY_ERROR",
        "repair_strategy": "Normalize columns",
        "recovery_path": [{"step": "one", "action": "   "}],
        "needs_replan": "false",
    }])
    agent = RecoveryAgent(llm_provider=stub)
    ctx = TaskContext(task_id="malformed_1", prompt="Analyze")
    ctx.add_code_version("df['X'].sum()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'X'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'X'", traceback_clean=""))

    res = await agent.diagnose_and_repair(ctx)
    assert res.needs_replan is False
    assert res.fallback_applied is True
    assert len(res.recovery_path) >= 2


@pytest.mark.asyncio
async def test_memory_store_enforces_lru_eviction_on_fresh_tasks():
    """
    Bug 4 regression test:
    Fresh tasks initialized through RecoveryAgent must respect max_sessions LRU eviction.
    """
    from app.agents.recovery.memory import RecoveryMemoryStore

    store = RecoveryMemoryStore(max_sessions=3)
    stub = StubLLMProvider(responses=[
        {"diagnosis": "d", "error_type": "NAME_ERROR", "repair_strategy": "s", "recovery_path": [{"step": 1, "action": "a"}]}
        for _ in range(4)
    ])
    agent = RecoveryAgent(llm_provider=stub, memory_store=store)

    for idx in range(4):
        ctx = TaskContext(task_id=f"lru_task_{idx}", prompt="Print x")
        ctx.add_code_version("print(x)\n")
        ctx.record_execution(ExecutionRecord(
            attempt=1, exit_code=1, stdout="", stderr="NameError: name 'x' is not defined",
            duration_ms=5, cpu_usage_pct=0.0, memory_usage_mb=5, artifacts=[],
        ))
        ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.NAME_ERROR, error_message="NameError: name 'x' is not defined", traceback_clean=""))
        await agent.diagnose_and_repair(ctx)

    assert len(store._caches) == 3
    assert "lru_task_0" not in store._caches
    assert list(store._caches.keys()) == ["lru_task_1", "lru_task_2", "lru_task_3"]


@pytest.mark.asyncio
async def test_near_duplicate_reworded_strategy_is_caught():
    """Verify slightly reworded repeated strategies are caught and pivoted/escalated."""
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "KeyError",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Normalize dataframe column names to lowercase",
            "recovery_path": [{"step": 1, "action": "Lowercase columns"}],
            "needs_replan": False,
        },
        {
            "diagnosis": "Same KeyError again",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Normalize the dataframe column names lowercase",
            "recovery_path": [{"step": 1, "action": "Lowercase columns again"}],
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(task_id="reword_1", prompt="Sum col")
    ctx.add_code_version("df['A'].sum()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'A'",
        duration_ms=5, cpu_usage_pct=0.0, memory_usage_mb=5, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'A'", traceback_clean=""))
    await agent.diagnose_and_repair(ctx)

    ctx.current_attempt = 2
    ctx.add_code_version("df['a'].sum()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=1, stdout="", stderr="KeyError: 'a'",
        duration_ms=5, cpu_usage_pct=0.0, memory_usage_mb=5, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=2, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'a'", traceback_clean=""))

    dec2 = await agent.diagnose_and_repair(ctx)
    assert dec2.fallback_applied is True
    assert dec2.needs_replan is True


@pytest.mark.asyncio
async def test_causal_relation_detects_regression_from_previous_strategy():
    """
    When Attempt 1's strategy leads to a code edit that introduces a new error on the
    edited line/symbol (e.g. NameError on _resolve_col), RecoveryAgent must classify
    strategy_relation='caused_by_previous_strategy' and NOT lock the broken edit as an invariant.
    """
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "KeyError on Revenue",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Use _resolve_col helper for dynamic column lookup",
            "recovery_path": [{"step": 1, "action": "Call _resolve_col(df, 'Revenue')"}],
            "needs_replan": False,
        },
        {
            "diagnosis": "_resolve_col was called without being defined",
            "error_type": "NAME_ERROR",
            "repair_strategy": "Define _resolve_col before calling it",
            "recovery_path": [{"step": 1, "action": "Add def _resolve_col(df, target) above lookup"}],
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(task_id="causal_1", prompt="Analyze sales")
    ctx.add_code_version("import pandas as pd\ndf = pd.read_csv('sales.csv')\ntotal = df['Revenue'].sum()\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'Revenue'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(
        attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean="",
    ))
    dec1 = await agent.diagnose_and_repair(ctx)
    assert dec1.strategy_relation == "initial"

    # Attempt 2: CodingAgent added _resolve_col call without defining it -> NameError on the new line
    ctx.current_attempt = 2
    ctx.add_code_version(
        "import pandas as pd\ndf = pd.read_csv('sales.csv')\ntotal = df[_resolve_col(df, 'Revenue')].sum()\n",
        agent="coding_agent",
    )
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=1, stdout="",
        stderr="NameError: name '_resolve_col' is not defined",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(
        attempt=2, error_type=ErrorType.NAME_ERROR,
        error_message="NameError: name '_resolve_col' is not defined",
        traceback_clean="",
        failing_line="total = df[_resolve_col(df, 'Revenue')].sum()",
    ))

    dec2 = await agent.diagnose_and_repair(ctx)
    assert dec2.transition_type == "new_error_after_code_change"
    assert dec2.strategy_relation == "caused_by_previous_strategy"
    assert dec2.preserved_invariants == []
    assert ctx.recovery_memory.kv_store["causal_1:attempt_1"].outcome == "caused_regression_new_error"
    assert any("_resolve_col" in ev for ev in dec2.relation_evidence)

    p2 = json.loads(stub.calls[1]["prompt"])
    assert p2["kv_memory_context"]["strategy_relation"] == "caused_by_previous_strategy"
    assert "CAUSAL REGRESSION DETECTED" in p2["CONTEXT_TRANSITION_NOTE"]


@pytest.mark.asyncio
async def test_causal_relation_treats_unrelated_new_error_as_independent():
    """
    When Attempt 1's fix resolves Error 1 and Attempt 2 fails with an unrelated Error 2,
    strategy_relation must be 'independent_new_error' and Attempt 1's fix stays in preserved_invariants.
    """
    stub = StubLLMProvider(responses=[
        {
            "diagnosis": "KeyError on Revenue",
            "error_type": "KEY_ERROR",
            "repair_strategy": "Normalize df.columns to lowercase",
            "recovery_path": [{"step": 1, "action": "Lowercase df.columns"}],
            "needs_replan": False,
        },
        {
            "diagnosis": "Missing sales_chart.png deliverable",
            "error_type": "OUTPUT_ERROR",
            "repair_strategy": "Save plot to sales_chart.png",
            "recovery_path": [{"step": 1, "action": "Call plt.savefig('sales_chart.png')"}],
            "needs_replan": False,
        },
    ])
    agent = RecoveryAgent(llm_provider=stub)

    ctx = TaskContext(
        task_id="indep_1",
        prompt="Plot sales_chart.png",
        plan={"expected_outputs": [{"name": "sales_chart.png", "required": True}]},
    )
    ctx.add_code_version("import pandas as pd\ndf = pd.read_csv('sales.csv')\nprint(df['Revenue'].sum())\n")
    ctx.record_execution(ExecutionRecord(
        attempt=1, exit_code=1, stdout="", stderr="KeyError: 'Revenue'",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_error(ErrorRecord(attempt=1, error_type=ErrorType.KEY_ERROR, error_message="KeyError: 'Revenue'", traceback_clean=""))
    await agent.diagnose_and_repair(ctx)

    ctx.current_attempt = 2
    ctx.add_code_version(
        "import pandas as pd\ndf = pd.read_csv('sales.csv')\ndf.columns = [c.lower() for c in df.columns]\nprint(df['revenue'].sum())\n",
        agent="coding_agent",
    )
    ctx.record_execution(ExecutionRecord(
        attempt=2, exit_code=0, stdout="1200", stderr="",
        duration_ms=10, cpu_usage_pct=0.0, memory_usage_mb=10, artifacts=[],
    ))
    ctx.record_validation(ValidationRecord(
        attempt=2, passed=False, score=0.4, checks=[],
        failures=["Required deliverable 'sales_chart.png' was not produced."],
        explanation="FALSE SUCCESS DETECTED", is_false_success=True,
    ))
    ctx.record_error(ErrorRecord(attempt=2, error_type=ErrorType.OUTPUT_ERROR, error_message="Missing sales_chart.png", traceback_clean=""))

    dec2 = await agent.diagnose_and_repair(ctx)
    assert dec2.transition_type == "new_error_after_code_change"
    assert dec2.strategy_relation == "independent_new_error"
    assert any("Normalize df.columns to lowercase" in inv for inv in dec2.preserved_invariants)



