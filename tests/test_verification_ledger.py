"""Verification facts survive compression, unrelated checks, and task recovery."""
import json
import pytest
from saiworks.model.prompt import ModelPromptBuilder
from saiworks.orchestration.session import SessionContext
from saiworks.orchestration.verification import KEY, MAX_CHECKS, load, projection
from saiworks.types import UserRequest, ToolResult


def session():
    s=SessionContext(UserRequest('Repair and verify.', '/project'))
    s.checkpoint.task_id='task-one'
    return s


def check(s, command, success=True, risk='test'):
    s.add_tool_result(ToolResult('run_tests' if risk=='test' else 'shell_exec',success,'private output',
        None if success else 'tool_failed',metadata={'execution_risk':risk,
        'action_arguments':{'command':command},'evidence':['test'] if success and risk=='test' else []}))


def test_other_success_cannot_clear_failed_check():
    s=session();check(s,'python verify.py',False);check(s,'python smoke.py')
    assert sorted(r['status'] for r in load(s.checkpoint)['checks'].values())==['execution_passed','failed']
    check(s,'python verify.py')
    assert all(r['status']=='execution_passed' for r in load(s.checkpoint)['checks'].values())
    assert max(r['attempts'] for r in load(s.checkpoint)['checks'].values())==2


def test_versions_failures_and_private_cognition():
    s=session();check(s,'verify');check(s,'other',False)
    s.checkpoint.workspace_revision+=1
    text=' '.join(projection(s.checkpoint))
    assert 'stale' in text and 'failed' in text
    before=s.checkpoint.runtime_state[KEY]
    s.add_tool_result(ToolResult('notebook_apply',True,'notes',metadata={'_notebook_control':True}))
    assert s.checkpoint.runtime_state[KEY]==before
    check(s,'ordinary shell',risk='execute')
    assert len(load(s.checkpoint)['checks'])==2


def test_restore_identity_and_original_history_independence():
    s=session();check(s,'verify',False)
    restored=session();restored.checkpoint.runtime_state=json.loads(json.dumps(s.checkpoint.runtime_state))
    assert projection(restored.checkpoint)==projection(s.checkpoint)
    s.model_history.clear();s.history.clear();s.tool_results.clear()
    assert projection(s.checkpoint)==projection(restored.checkpoint)
    restored.checkpoint.task_id='different-task'
    with pytest.raises(ValueError):load(restored.checkpoint)


def test_capacity_preserves_failures_and_reports_unknown_new_checks():
    s=session()
    for i in range(MAX_CHECKS):check(s,f'check-{i}',False)
    check(s,'new-check')
    data=load(s.checkpoint)
    assert data['overflow'] and len(data['checks'])==MAX_CHECKS
    assert all(r['status']=='failed' for r in data['checks'].values())
    assert 'capacity reached' in ' '.join(projection(s.checkpoint))


def test_prompt_contains_bounded_status_not_command_or_output():
    s=session();check(s,'verify PRIVATE_COMMAND_MARKER',False)
    s.checkpoint.blockers.clear()  # Existing blocker projection separately retains failure details.
    text=' '.join(ModelPromptBuilder()._format_checkpoint(s.checkpoint))
    assert 'test execution ledger' in text and 'failed' in text
    assert KEY not in text and 'PRIVATE_COMMAND_MARKER' not in text and 'private output' not in text


def test_invalid_snapshot_is_rejected():
    s=session();s.checkpoint.runtime_state[KEY]=json.dumps({'version':1,'task_id':'task-one','checks':{'bad':{}},'overflow':False})
    with pytest.raises(ValueError):load(s.checkpoint)


def test_real_runtime_projects_failure_after_other_test_passes(tmp_path):
    from saiworks.observability.logger import InMemoryLogger
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.runtime import Runtime
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.base import SimpleTool
    from saiworks.tools.registry import ToolRegistry
    from saiworks.types import ModelReply, ToolAction
    logger=InMemoryLogger(str(tmp_path/'runs'));registry=ToolRegistry(logger)
    registry.register(SimpleTool('run_tests','test',{},
        lambda action,context:ToolResult('run_tests',action.arguments['command']=='smoke','test exit'),
        input_schema={'type':'object','properties':{'command':{'type':'string'}},'required':['command']},
        risk_level='test',evidence_kinds=['test']))
    calls=[]
    class Model:
        def respond(self,session):
            calls.append(1)
            if len(calls)<=2:
                return ModelReply(message='Check selected requirement.',actions=[ToolAction('run_tests',{'command':'verify' if len(calls)==1 else 'smoke'})])
            rows=load(session.checkpoint)['checks']
            assert any(row['status']=='failed' for row in rows.values())
            text=' '.join(ModelPromptBuilder()._format_checkpoint(session.checkpoint))
            assert '"failed": 1' in text
            return ModelReply(message='Partial delivery: verification remains failed.',done=True)
    engine=ExecutionEngine(Model(),registry,Guardrails(DefaultPolicy('full-access'),logger),logger)
    result=Runtime(engine,logger).execute(UserRequest('Check this work.',str(tmp_path)))
    assert 'remains failed' in result.final_message
    events=[e for e in logger.events if e.name=='verification.updated']
    assert len(events)==2 and events[-1].payload['failed_checks']==1


def test_script_labels_are_useful_but_do_not_project_credential_patterns():
    s=session();check(s,'python verify.py',False)
    assert 'verify.py' in ' '.join(projection(s.checkpoint))
    secret='sk-'+'a'*40
    check(s,'python '+secret+'.py',False)
    assert secret not in ' '.join(projection(s.checkpoint))
