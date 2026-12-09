from saiworks.orchestration.engine import ExecutionEngine
from saiworks.types import ToolResult


def engine():
    return object.__new__(ExecutionEngine)


def test_unbound_backend_keeps_old_failure_and_arbitrary_success_cannot_resolve():
    value=engine();failed=ToolResult('shell_exec',False,'zip unavailable','tool_failed')
    success=ToolResult('run_tests',True,'unrelated success')
    assert value._unresolved_results([failed,success])==[failed]
    value.result_recovery_verifier=lambda result:False
    assert value._unresolved_results([failed,success])==[failed]


def test_trusted_backend_receipt_never_waives_permission_or_security_errors():
    value=engine();value.result_recovery_verifier=lambda result:True
    failed=ToolResult('shell_exec',False,'goal failed','tool_failed')
    denied=ToolResult('shell_exec',False,'denied','approval_denied')
    security=ToolResult('shell_exec',False,'blocked','blocked_by_security_policy')
    assert value._unresolved_results([failed,denied,security])==[denied,security]
