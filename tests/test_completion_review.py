"""No-fee completion handoff review: bounded and not semantic verification."""
import pytest

from saiworks.observability.logger import InMemoryLogger
from saiworks.orchestration.control import CompletionPolicy
from saiworks.orchestration.engine import ExecutionEngine
from saiworks.orchestration.session import SessionContext
from saiworks.resources import BudgetManager, BudgetLimits
from saiworks.runtime import Runtime
from saiworks.safety.guardrails import Guardrails
from saiworks.safety.policy import DefaultPolicy
from saiworks.tools.base import SimpleTool
from saiworks.tools.registry import ToolRegistry
from saiworks.types import ModelReply, ToolAction, ToolResult, UserRequest


def state():
    session = SessionContext(UserRequest('Deliver and verify.', '/repo'))
    session.tool_results.append(ToolResult('write_file', True, 'saved',
        metadata={'evidence': ['workspace_change', 'artifact']}))
    return session


def test_review_opt_in_and_readonly_and_failed_write():
    policy = CompletionPolicy()
    session = state()
    assert not policy.completion_review(session)
    policy.review_before_completion = True
    session.tool_results.clear()
    assert not policy.completion_review(session)
    session.tool_results.append(ToolResult('write_file', False, 'failed', metadata={'evidence': ['artifact']}))
    assert not policy.completion_review(session)


def test_review_once_checkpoint_restore_and_task_isolation():
    policy = CompletionPolicy(); policy.review_before_completion = True
    session = state()
    assert 'known failed acceptance checks' in policy.completion_review(session)
    assert not policy.completion_review(session)
    resumed = state(); resumed.checkpoint.runtime_state.update(session.checkpoint.runtime_state)
    assert not policy.completion_review(resumed)
    assert policy.completion_review(state())


def test_review_skipped_in_final_window_and_at_request_limit():
    policy = CompletionPolicy(); policy.review_before_completion = True
    session = state()
    session.budget = BudgetManager(seconds=100, clock=lambda: 0.)
    session.budget.deadline = 1.
    assert not policy.completion_review(session)
    assert '_completion_review_v1' not in session.checkpoint.runtime_state
    session.budget = BudgetManager(limits=BudgetLimits(max_requests=1))
    session.budget._row('main')['requests'] = 1
    assert not policy.completion_review(session)
    session.budget = BudgetManager()
    session.budget._row('main')['tokens'] = session.budget.limits.max_tokens
    assert not policy.completion_review(session)


def test_real_loop_review_has_one_extra_turn_and_can_report_partial(tmp_path):
    logger = InMemoryLogger(str(tmp_path / 'runs'))
    tools = ToolRegistry(logger)
    tools.register(SimpleTool('write_file', 'write', {},
        lambda action, context: ToolResult('write_file', True, 'saved'),
        evidence_kinds=['workspace_change', 'artifact']))
    seen = []
    class Model:
        def respond(self, session):
            seen.append(session)
            if len(seen) == 1:
                return ModelReply(message='Writing', actions=[ToolAction('write_file', {})])
            if len(seen) == 2:
                return ModelReply(message='Everything complete.', done=True)
            assert any('CURRENT deliverables' in r.output for r in session.tool_results)
            return ModelReply(message='Partial delivery: convergence remains failed and must be repaired.', done=True)
    engine = ExecutionEngine(Model(), tools, Guardrails(DefaultPolicy('full-access'), logger), logger, max_turns=8)
    engine.completion_policy.review_before_completion = True
    result = Runtime(engine, logger).execute(UserRequest('Deliver result.', str(tmp_path)))
    assert len(seen) == 3
    assert 'convergence remains failed' in result.final_message
    # completed describes the runtime lifecycle, not engineering success.
    assert result.outcome == 'completed'


@pytest.mark.parametrize('enabled,max_turns,max_attempts', [(False, 8, 0), (True, 2, 0), (True, 8, 2)])
def test_legacy_and_last_available_turn_are_not_delayed(tmp_path, enabled, max_turns, max_attempts):
    logger = InMemoryLogger(str(tmp_path / 'runs'))
    tools = ToolRegistry(logger)
    tools.register(SimpleTool('save', 'save', {},
        lambda action, context: ToolResult('save', True, 'saved'), evidence_kinds=['artifact']))
    calls = []
    class Model:
        def respond(self, session):
            calls.append(1)
            return (ModelReply(message='Save', actions=[ToolAction('save', {})]) if len(calls) == 1
                    else ModelReply(message='Delivered current result.', done=True))
    engine = ExecutionEngine(Model(), tools, Guardrails(DefaultPolicy('full-access'), logger), logger,
                             max_turns=max_turns, max_model_attempts=max_attempts)
    engine.completion_policy.review_before_completion = enabled
    result = Runtime(engine, logger).execute(UserRequest('Deliver.', str(tmp_path)))
    assert result.outcome == 'completed'
    assert len(calls) == 2


def test_missing_required_evidence_is_not_waived_by_review():
    policy = CompletionPolicy(); policy.review_before_completion = True
    session = state()
    session.checkpoint.unmet_deliverables = ['test']
    assert 'test' in policy.completion_problem('All complete.', session, [])
    policy.completion_review(session)
    assert 'test' in policy.completion_problem('All complete.', session, [])
