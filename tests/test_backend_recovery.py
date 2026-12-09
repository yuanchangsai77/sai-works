"""Ordinary failures remain facts; handoff does not certify acceptance."""
import pytest
from saiworks.orchestration.engine import ExecutionEngine
from saiworks.orchestration.control import CompletionPolicy
from saiworks.types import ToolResult, ModelReply, ToolAction, UserRequest


def engine(enabled=False):
    value = object.__new__(ExecutionEngine)
    value.completion_policy = CompletionPolicy()
    value.completion_policy.allow_completion_after_tool_failure = enabled
    return value


def test_default_remains_conservative_and_history_is_not_cleared():
    failed = ToolResult('shell_exec', False, 'failed', 'tool_failed')
    results = [failed, ToolResult('run_tests', True, 'unrelated')]
    assert engine()._aggregate_outcome(results) == 'stalled'
    value = engine(True)
    assert value._unresolved_results(results) == [failed]
    assert value._aggregate_outcome(results) == 'completed'
    assert failed.success is False


@pytest.mark.parametrize('code', ['approval_required', 'approval_denied',
    'blocked_by_policy', 'blocked_by_security_policy', 'file_changed_since_read',
    'file_not_read', 'model_output_invalid', 'tool_timeout'])
def test_only_ordinary_tool_failed_is_nonfatal(code):
    result = ToolResult('operation', False, 'blocked', code)
    assert engine(True)._aggregate_outcome([result]) != 'completed'


@pytest.mark.parametrize('operation', ['shell_exec', 'run_tests', 'download', 'write_file'])
def test_model_may_handoff_without_automatic_retry(tmp_path, operation):
    from saiworks.observability.logger import InMemoryLogger
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.base import SimpleTool
    from saiworks.tools.registry import ToolRegistry
    from saiworks.runtime import Runtime
    logger = InMemoryLogger(base_dir=str(tmp_path / 'runs'))
    tools = ToolRegistry(logger)
    calls = []
    def fail(*_):
        calls.append(operation)
        return ToolResult(operation, False, 'operation unsuccessful', 'tool_failed')
    tools.register(SimpleTool(operation, 'operation', {}, fail, risk_level='read'))
    class Model:
        def respond(self, session):
            if not calls:
                return ModelReply('Try operation.', actions=[ToolAction(operation)])
            return ModelReply('Partial handoff: operation failed; result remains unverified.', done=True)
    value = ExecutionEngine(Model(), tools, Guardrails(DefaultPolicy('full-access'), logger), logger)
    value.completion_policy.allow_completion_after_tool_failure = True
    summary = Runtime(value, logger).execute(UserRequest('Investigate available data.', str(tmp_path)))
    assert summary.outcome == 'completed'
    assert calls == [operation]
    assert any(not row.success and row.error_code == 'tool_failed' for row in summary.tool_results)


def test_missing_explicit_evidence_is_not_waived_by_ordinary_failure():
    from types import SimpleNamespace
    failed = ToolResult('shell_exec', False, 'failed', 'tool_failed')
    session = SimpleNamespace(tool_results=[failed], checkpoint=SimpleNamespace(unmet_deliverables=['test']))
    value = engine(True)
    assert 'evidence is still missing' in value._completion_problem('Work completed.', session)
    assert value._completion_problem('done', session)


def test_handoff_does_not_rewrite_verification_ledger():
    from saiworks.orchestration.session import SessionContext
    from saiworks.orchestration.verification import KEY, load
    session = SessionContext(UserRequest('Inspect test results.', '/project'))
    failed = ToolResult('run_tests', False, 'assertion failed', 'tool_failed', metadata={
        'execution_risk': 'test', 'action_arguments': {'command': 'python verify.py'}})
    session.add_tool_result(failed)
    snapshot = session.checkpoint.runtime_state[KEY]
    assert engine(True)._aggregate_outcome(session.tool_results) == 'completed'
    assert session.checkpoint.runtime_state[KEY] == snapshot
    assert next(iter(load(session.checkpoint)['checks'].values()))['status'] == 'failed'


@pytest.mark.parametrize('outcome', ['interrupted', 'runtime_error', 'stalled', 'blocked'])
def test_policy_never_promotes_noncompleted_terminal_summary(outcome):
    from types import SimpleNamespace
    from saiworks.orchestration.finalize import RunFinalizer
    from saiworks.types import ExecutionSummary
    from saiworks.observability.logger import InMemoryLogger
    value = SimpleNamespace(
        _unresolved_results=lambda results: [],
        _runtime_blockers=lambda results, summary: [],
        _aggregate_outcome=lambda results: 'completed')
    value._run_state = SimpleNamespace(terminal_summary=None, turn_count=0, model_attempts=0,
        real_tool_actions=0, duplicate_skips=0, invalid_completion_count=0,
        model_seconds=0, tool_seconds=0, approval_wait_seconds=0)
    value.current_session = None
    value._keep_tool_state = True
    value.capability_warehouse = None
    value._execution_context = SimpleNamespace(cancellation=SimpleNamespace(is_set=lambda:False))
    value.logger = InMemoryLogger()
    summary = ExecutionSummary('Stopped; results unverified.', [], outcome=outcome)
    assert RunFinalizer(value).finish(summary).outcome == outcome
