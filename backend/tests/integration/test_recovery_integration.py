"""Integration Tests for RecoveryAgent (Path Planning) <-> CodingAgent <-> Master <-> DB."""
import uuid
import pytest
from sqlalchemy import select

from app.agents.master.orchestrator import MasterAgentOrchestrator
from app.agents.master.state_machine import TaskStateMachine
from app.agents.recovery.schemas import RecoveryDecision, RecoveryStep
from app.core.events import event_bus
from app.database.models import CodeVersionModel, ErrorModel, RepairModel, TaskEventModel
from app.database.repositories import TaskRepository
from app.database.session import AsyncSessionLocal, init_db
from app.schemas.enums import ErrorType, EventType, TaskState


@pytest.fixture(autouse=True)
async def setup_db():
    await init_db()


def test_fsm_allows_repairing_to_replanning():
    """Verify FSM permits REPAIRING -> REPLANNING when RecoveryAgent requests replan."""
    fsm = TaskStateMachine()
    fsm.transition(TaskState.PLANNING)
    fsm.transition(TaskState.PLAN_READY)
    fsm.transition(TaskState.GENERATING)
    fsm.transition(TaskState.SECURITY_CHECK)
    fsm.transition(TaskState.EXECUTING)
    fsm.transition(TaskState.OBSERVING)
    fsm.transition(TaskState.ANALYZING_FAILURE)
    fsm.transition(TaskState.REPAIRING)
    fsm.transition(TaskState.REPLANNING, reason="Recovery Agent requested strategy replan")
    assert fsm.current_state == TaskState.REPLANNING


@pytest.mark.asyncio
async def test_recovery_db_persistence_and_coding_agent_applies_fix_plan():
    """
    Verify RecoveryAgent validates error and emits recovery_path, while CodingAgent
    applies the fix plan to produce attempt_2 and persist everything to DB & EventBus.
    """
    task_id = f"int_recovery_db_{uuid.uuid4().hex[:8]}"
    queue = await event_bus.subscribe(task_id)

    try:
        async with AsyncSessionLocal() as session:
            repo = TaskRepository(session)
            await repo.create_task(
                task_id=task_id,
                prompt="Analyze sales.csv and generate sales_chart.png (inject_key_error)",
                max_retries=3,
            )

            orch = MasterAgentOrchestrator(
                task_id=task_id,
                prompt="Analyze sales.csv and generate sales_chart.png (inject_key_error)",
                db_session=session,
                max_retries=3,
            )
            summary = await orch.run()

        assert summary["state"] == TaskState.COMPLETED.value
        assert summary["total_attempts"] == 2
        assert summary["recovery_cache_summary"] is not None
        assert summary["recovery_cache_summary"]["entries_count"] == 1
        assert summary["recovery_cache_summary"]["entries"][0]["outcome"] == "succeeded"
        assert summary["recovery_cache_summary"]["entries"][0]["diff_summary"] != "Pending next code generation."
        assert "lines:" in summary["recovery_cache_summary"]["entries"][0]["diff_summary"]

        emitted_events = []
        while not queue.empty():
            emitted_events.append(queue.get_nowait())
        emitted_types = [e["type"] for e in emitted_events]

        assert EventType.RECOVERY_STARTED.value in emitted_types
        assert EventType.REPAIR_PRODUCED.value in emitted_types
        assert EventType.RETRY_STAGED.value in emitted_types

        repair_evt = next(e for e in emitted_events if e["type"] == EventType.REPAIR_PRODUCED.value)
        assert repair_evt["details"]["error_validated"] is True
        assert repair_evt["details"]["target_agent"] == "coding_agent"
        assert repair_evt["details"]["transition_type"] == "first_failure"
        assert repair_evt["details"]["memory_summary"]
        assert len(repair_evt["details"]["recovery_path"]) >= 1

        async with AsyncSessionLocal() as check_session:
            code_vers = (
                await check_session.execute(
                    select(CodeVersionModel)
                    .where(CodeVersionModel.task_id == task_id)
                    .order_by(CodeVersionModel.version.asc())
                )
            ).scalars().all()
            assert len(code_vers) == 2
            assert code_vers[1].agent_name == "coding_agent"
            assert "Applied Recovery Path (KEY_ERROR)" in (code_vers[1].modification_reason or "")
            assert code_vers[1].diff_from_parent is not None

            repairs = (
                await check_session.execute(
                    select(RepairModel).where(RepairModel.task_id == task_id)
                )
            ).scalars().all()
            assert len(repairs) == 1
            assert repairs[0].diagnosis
            assert repairs[0].repair_strategy
            assert repairs[0].patch_summary is not None

            errors = (
                await check_session.execute(
                    select(ErrorModel).where(ErrorModel.task_id == task_id)
                )
            ).scalars().all()
            assert len(errors) == 1
            assert errors[0].error_type == ErrorType.KEY_ERROR.value

            db_events = (
                await check_session.execute(
                    select(TaskEventModel).where(TaskEventModel.task_id == task_id)
                )
            ).scalars().all()
            db_event_types = {e.event_type for e in db_events}
            assert EventType.REPAIR_PRODUCED.value in db_event_types
            assert EventType.RETRY_STAGED.value in db_event_types
    finally:
        await event_bus.unsubscribe(task_id, queue)


@pytest.mark.asyncio
async def test_recovery_needs_replan_triggers_replanning_and_completes():
    """Verify MasterAgentOrchestrator cleanly handles needs_replan=True from RecoveryAgent."""
    task_id = f"int_recovery_replan_{uuid.uuid4().hex[:8]}"
    orch = MasterAgentOrchestrator(
        task_id=task_id,
        prompt="Analyze sales.csv and generate sales_chart.png (inject_key_error)",
        max_retries=3,
    )

    original_diagnose = orch.recovery.diagnose_and_repair
    called_once = False

    async def mock_replan_first(ctx):
        nonlocal called_once
        if not called_once:
            called_once = True
            return RecoveryDecision(
                error_validated=True,
                diagnosis="Column schema requires complete strategy replan.",
                error_type=ErrorType.KEY_ERROR,
                repair_strategy="Trigger PlannerAgent replanning.",
                recovery_path=[
                    RecoveryStep(step=1, action="Re-plan schema inspection before aggregation", target="sales.csv")
                ],
                target_agent="planner_agent",
                confidence=0.4,
                needs_replan=True,
                strategy_tag="replan_recommended",
            )
        return await original_diagnose(ctx)

    orch.recovery.diagnose_and_repair = mock_replan_first

    summary = await orch.run()
    assert summary["state"] == TaskState.COMPLETED.value
    assert any(log.to_state == TaskState.REPLANNING for log in orch.fsm.history)
    assert orch.context.repair_history[0].needs_replan is True


@pytest.mark.asyncio
async def test_timeout_recovery_records_repair_and_events():
    """Verify TIMEOUT branch validates error, plans optimization path, and delegates to CodingAgent."""
    task_id = f"int_recovery_timeout_{uuid.uuid4().hex[:8]}"
    queue = await event_bus.subscribe(task_id)

    try:
        orch = MasterAgentOrchestrator(
            task_id=task_id,
            prompt="Analyze sales.csv and generate sales_chart.png",
            max_retries=3,
        )
        original_exec = orch.executor.execute_code
        calls = 0

        async def mock_timeout_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {
                    "status": "failed",
                    "exit_code": 124,
                    "stdout": "",
                    "stderr": "SandboxTimeout: Terminated after 30s",
                    "duration_ms": 30000.0,
                    "cpu_usage_pct": 1.0,
                    "memory_usage_mb": 64.0,
                    "oom_killed": False,
                    "timeout": True,
                    "artifacts": [],
                    "runner": "local_isolated_fallback",
                }
            return await original_exec(*args, **kwargs)

        orch.executor.execute_code = mock_timeout_once

        summary = await orch.run()
        assert summary["state"] == TaskState.COMPLETED.value
        assert len(orch.context.repair_history) == 1
        assert orch.context.repair_history[0].error_type == ErrorType.TIMEOUT
        assert orch.context.code_versions[1].agent == "coding_agent"

        emitted = []
        while not queue.empty():
            emitted.append(queue.get_nowait()["type"])
        assert EventType.RECOVERY_STARTED.value in emitted
        assert EventType.REPAIR_PRODUCED.value in emitted
        assert EventType.RETRY_STAGED.value in emitted
    finally:
        await event_bus.unsubscribe(task_id, queue)


@pytest.mark.asyncio
async def test_repeated_same_error_calls_recovery_agent_before_replanning():
    """
    Verify that when the exact same error occurs twice in a row, MasterAgentOrchestrator
    still invokes RecoveryAgent BEFORE replanning, records 'same_error_repeated' in KV cache,
    and passes RecoveryAgent's RECOVERY_FIX_PLAN (with avoid_strategies) to PlannerAgent.
    """
    task_id = f"int_repeat_recovery_{uuid.uuid4().hex[:8]}"
    orch = MasterAgentOrchestrator(
        task_id=task_id,
        prompt="Analyze sales.csv and generate sales_chart.png (inject_key_error)",
        max_retries=4,
    )

    # Make CodingAgent repeat the broken KeyError code on attempt 2 (until replan happens)
    original_gen = orch.coder.generate_code
    gen_calls = 0

    async def mock_coder(*args, **kwargs):
        nonlocal gen_calls
        gen_calls += 1
        if gen_calls <= 2:
            # Force attempt 1 and attempt 2 to hit the same KeyError
            return await original_gen(
                task_prompt="Analyze sales.csv and generate sales_chart.png (inject_key_error)",
                plan=kwargs.get("plan"),
                available_files=kwargs.get("available_files"),
                context_notes=None,
            )
        return await original_gen(*args, **kwargs)

    orch.coder.generate_code = mock_coder

    # Spy on PlannerAgent.plan to confirm it receives RecoveryAgent's RECOVERY_FIX_PLAN on replan
    original_plan = orch.planner.plan
    planner_prompts = []

    async def spy_plan(*args, **kwargs):
        planner_prompts.append(kwargs.get("task_prompt") or (args[0] if args else ""))
        return await original_plan(*args, **kwargs)

    orch.planner.plan = spy_plan

    summary = await orch.run()

    assert summary["state"] == TaskState.COMPLETED.value
    # RecoveryAgent MUST have run on both Attempt 1 and Attempt 2 before replanning
    assert len(orch.context.repair_history) >= 2
    snap = summary["recovery_cache_summary"]
    assert snap["entries_count"] >= 2
    assert snap["entries"][0]["outcome"] == "same_error_persisted"
    assert len(snap["blocked_strategies"]) >= 1
    assert any("RECOVERY_FIX_PLAN" in p and "DO NOT REPEAT" in p for p in planner_prompts)

