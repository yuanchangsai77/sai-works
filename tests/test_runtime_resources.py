"""Real runtime paths with fake model/clock: no network or billing."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from saiworks.context.packager import ContextSegment
from saiworks.model.client import OpenAICompatibleModelClient
from saiworks.observability.logger import InMemoryLogger
from saiworks.orchestration.session import SessionContext
from saiworks.orchestration.supervision import RuntimeSupervisor
from saiworks.resources import BudgetManager,BudgetLimits,ResourceExhausted
from saiworks.runtime_knowledge import KnowledgeBinding,HistoryArchive
from saiworks.types import UserRequest,TaskCheckpoint
from test_notebook_runtime import runtime,current_view


class Clock:
    value=0.
    def __call__(self):return self.value


class FakeClient(OpenAICompatibleModelClient):
    def __init__(self):
        super().__init__('http://mock','model-v1');self.calls=[];self.response='short summary';self.error=None
    def _post_json(self,url,payload,*,request_id=None):
        self.calls.append(payload)
        if self.error:raise self.error
        return {'choices':[{'message':{'content':self.response},'finish_reason':'stop'}],
                'usage':{'prompt_tokens':10,'completion_tokens':3,'completion_tokens_details':{'reasoning_tokens':1}}}


def session(tmp_path):
    value=SessionContext(UserRequest('Preserve objective and constraints.',str(tmp_path)))
    value.budget=BudgetManager(seconds=100,logger=InMemoryLogger(str(tmp_path/'runs')))
    return value


def test_compaction_one_call_for_million_characters_and_original_unchanged(tmp_path):
    client=FakeClient();state=session(tmp_path);body='original data '*100000
    first=client._compress_context_segment(ContextSegment(body,'history'),2000,state)
    assert first.endswith('short summary') and first.startswith('Partial summary')
    assert len(client.calls)==1
    assert len(client.calls[0]['messages'][1]['content'])<24500
    assert body=='original data '*100000
    # Same request build cannot invoke another auxiliary call, even for new input.
    second=client._compress_context_segment(ContextSegment(body+'new','history'),2000,state)
    assert '[PARTIAL' in second and len(client.calls)==1


def test_already_fitting_history_does_not_call_model(tmp_path):
    client=FakeClient();state=session(tmp_path)
    assert client._compress_context_segment(ContextSegment('known fact','history'),2000,state)=='known fact'
    assert client.calls==[]


@pytest.mark.parametrize('kind',['timeout','too_long','upstream_usage','length'])
def test_compaction_faults_degrade_without_recursive_requests(tmp_path,kind):
    client=FakeClient();state=session(tmp_path)
    if kind=='timeout':client.error=TimeoutError('mock timeout')
    elif kind=='too_long':client.response='excessive'*1000
    elif kind=='upstream_usage':
        def response(url,payload,**kwargs):
            client.calls.append(payload)
            return {'choices':[{'message':{'content':'short'}}], 'usage':{'prompt_tokens':5,'completion_tokens':9000}}
        client._post_json=response
    else:
        def response(url,payload,**kwargs):
            client.calls.append(payload)
            return {'choices':[{'message':{'content':'cut'},'finish_reason':'length'}],'usage':{'prompt_tokens':5,'completion_tokens':3}}
        client._post_json=response
    text=client._compress_context_segment(ContextSegment('source '*50000,'history'),1500,state)
    assert '[PARTIAL' in text and len(text)<=1500
    assert len(client.calls)==1 and state.compaction_active is False
    assert state.budget.rows['compression']['requests']==1
    if kind=='upstream_usage':assert state.budget.rows['compression']['overshoots']==1


def test_compaction_content_cache_ignores_workspace_revision_and_tracks_model(tmp_path):
    client=FakeClient();state=session(tmp_path);segment=ContextSegment('same '*5000,'history')
    client._compress_context_segment(segment,1000,state)
    state.compaction_calls=0;state.checkpoint.workspace_revision+=1
    client._compress_context_segment(segment,1000,state)
    assert len(client.calls)==1
    state.compaction_calls=0;client.model='different-version'
    client._compress_context_segment(segment,1000,state)
    assert len(client.calls)==2


def test_recursive_compaction_cannot_call_second_provider(tmp_path):
    client=FakeClient();state=session(tmp_path)
    def response(url,payload,**kwargs):
        client.calls.append(payload)
        nested=client._compress_context_segment(ContextSegment('nested '*2000,'history'),500,state)
        assert '[PARTIAL' in nested
        return {'choices':[{'message':{'content':'short'}}],'usage':{'prompt_tokens':2,'completion_tokens':2}}
    client._post_json=response
    assert client._compress_context_segment(ContextSegment('source '*10000,'history'),1000,state).endswith('short')
    assert len(client.calls)==1


def test_compression_budget_five_percent_and_parent_deadline():
    clock=Clock();budget=BudgetManager(seconds=100,clock=clock)
    lease,duration=budget.begin('compression',max_output=10)
    assert duration==5
    clock.value=5;budget.finish(lease,{'prompt_tokens':1,'completion_tokens':1})
    with pytest.raises(ResourceExhausted):budget.begin('compression',max_output=10)
    # Exhausting compression does not exhaust main work.
    main,_=budget.begin('main',max_output=10)
    budget.finish(main,{'prompt_tokens':1,'completion_tokens':1})
    clock.value=96
    assert budget.finalizing
    with pytest.raises(ResourceExhausted):budget.begin('compression')
    clock.value=100
    with pytest.raises(ResourceExhausted):budget.begin('main')


def test_budget_accounts_reasoning_once_and_failed_unknown_requests():
    budget=BudgetManager(seconds=100)
    lease,_=budget.begin('main',estimated_input=100,max_output=20)
    budget.finish(lease,{'prompt_tokens':10,'completion_tokens':8,'completion_tokens_details':{'reasoning_tokens':6}})
    assert budget.rows['main']['tokens']==18 and budget.rows['main']['reasoning_tokens']==6
    lease,_=budget.begin('main',estimated_input=100,max_output=20);budget.finish(lease)
    assert budget.rows['main']['tokens']==138
    assert budget.rows['main']['unknown_usage']==1


def test_child_and_parallel_compression_share_ledger():
    budget=BudgetManager(seconds=100)
    child=budget.child();assert child is budget
    budget.begin('compression')
    with pytest.raises(ResourceExhausted):child.begin('compression')
    child.begin('child',estimated_input=10,max_output=10)
    assert budget.rows['child']['requests']==1


def test_pending_charge_survives_restoration_without_free_retry():
    checkpoint=TaskCheckpoint();clock=Clock()
    budget=BudgetManager(seconds=100,checkpoint=checkpoint,clock=clock)
    budget.begin('compression',estimated_input=100,max_output=100)
    restored=BudgetManager(seconds=100,checkpoint=checkpoint,clock=clock)
    assert restored.rows['compression']['tokens']==200
    assert restored.rows['compression']['unknown_usage']==1
    with pytest.raises(ResourceExhausted):restored.begin('compression')


def test_budget_limit_validation_and_corrupt_ledger_fail_closed():
    with pytest.raises(ValueError):BudgetLimits(compression_fraction=2)
    checkpoint=TaskCheckpoint(runtime_state={'_resources_v1':'{"version":0}'})
    with pytest.raises(ValueError):BudgetManager(checkpoint=checkpoint)


def test_structured_state_persistence_isolation_and_no_trusted_evidence(tmp_path):
    logger=InMemoryLogger(str(tmp_path/'runs'));root=tmp_path/'private'
    binding=KnowledgeBinding(root,'owner','task','Original objective',logger)
    changed=binding.call('task_state',{'action':'update','expected_revision':0,'changes':{
        'plan':['Compute forces'],'verification_results':['self-claimed pass'],'deliverables':['/app/output/report.md']}})
    assert changed['revision']==1
    restored=KnowledgeBinding(root,'owner','task','Original objective',logger)
    assert restored.state()['state']['plan']==['Compute forces']
    assert KnowledgeBinding(root,'owner','other','Other objective',logger).state()['state']['plan']==[]
    with pytest.raises(ValueError):binding.call('task_state',{'action':'update','expected_revision':0,'changes':{'goal':'stale'}})
    with pytest.raises(ValueError):binding.call('task_state',{'action':'update','expected_revision':1,'changes':{'budget':'unlimited'}})


def test_history_exact_retrieval_search_and_tamper_rejection(tmp_path):
    archive=HistoryArchive(tmp_path/'history');source='known formula = V*k/sum(k)\n'+'z'*20000
    identity=archive.add('source',source)
    assert archive.add('source',source)==identity
    assert archive.search('formula')['matches'][0]['id']==identity
    assert archive.read(identity,offset=100,max_chars=200)['content']==source[100:300]
    (archive.root/(identity+'.json')).write_text('{}')
    with pytest.raises(Exception):archive.read(identity)
    with pytest.raises(ValueError):archive.read('../other')


def test_real_loop_state_then_notebook_ablation_keeps_state_tool(tmp_path):
    actions=[('task_state',{'action':'update','expected_revision':0,'changes':{'plan':['Compute from R2']}}),'Plan recorded.']
    rt,model,tools,_=runtime(tmp_path,actions,enabled=False)
    result=rt.execute(UserRequest('Maintain a task plan.',str(tmp_path),{'task_id':'a','session_id':'s'}))
    assert result.outcome=='completed'
    assert 'Compute from R2' in json.dumps(model.requests[1])
    assert any(d.name=='task_state' for d in tools.definitions())
    assert not any(d.name.startswith('notebook_') for d in tools.definitions())
    assert result.checkpoint.artifacts==[] and result.checkpoint.evidence==[]


def test_supervision_is_bounded_and_never_calls_provider(tmp_path):
    state=session(tmp_path);logger=InMemoryLogger(str(tmp_path/'logs'))
    for _ in range(40):
        supervisor=RuntimeSupervisor(state,logger)
        supervisor.after_turn([],[],False)
        RuntimeSupervisor(state,logger).before_request()
    events=[e for e in logger.events if e.name=='supervisor.intervention']
    assert len(events)==1 and events[0].payload['code']=='NO_OBSERVABLE_PROGRESS'
    assert state.budget.rows=={}
    assert len([e for e in logger.events if e.name=='supervisor.effect'])==1


def test_initial_state_goal_survives_restart_before_model_updates(tmp_path):
    logger=InMemoryLogger(str(tmp_path/'runs'))
    first=KnowledgeBinding(tmp_path/'private','owner','task','Original protected objective',logger)
    assert first.state()['revision']==0
    restored=KnowledgeBinding(tmp_path/'private','owner','task','Later resume wording',logger)
    assert restored.state()['state']['goal']=='Original protected objective'
    assert restored.state()['revision']==0


def test_durable_resource_ledger_and_supervision_do_not_reset_on_new_binding(tmp_path):
    logger=InMemoryLogger(str(tmp_path/'runs'));root=tmp_path/'private'
    knowledge=KnowledgeBinding(root,'owner','task','objective',logger)
    budget=BudgetManager(seconds=100);budget._persist=knowledge.save_budget
    identity,_=budget.begin('main',estimated_input=100,max_output=20)
    budget.finish(identity,{'prompt_tokens':10,'completion_tokens':5})
    knowledge.save_supervision({'version':1,'issued':['NO_OBSERVABLE_PROGRESS'],'stalled':10,'pending':None,'guidance':['known notice']})
    other=KnowledgeBinding(root,'owner','task','objective',logger)
    checkpoint=TaskCheckpoint(runtime_state={'_resources_v1':other.load_budget()})
    resumed=BudgetManager(seconds=100,checkpoint=checkpoint)
    assert resumed.rows['main']['requests']==1 and resumed.rows['main']['tokens']==15
    assert json.loads(other.load_supervision())['issued']==['NO_OBSERVABLE_PROGRESS']


def test_history_control_characters_use_bounded_pages(tmp_path):
    history=HistoryArchive(tmp_path/'history');content='\x01'*20000
    identity=history.add('control characters',content)
    page=history.read(identity,max_chars=8000)
    assert len(json.dumps(page['content']).encode())<=12000
    assert page['next_offset']==len(page['content'])


def test_compression_budget_denial_does_not_consume_legacy_model_attempt(tmp_path):
    client=FakeClient();state=session(tmp_path)
    state.budget.rows['compression']={'requests':64,'tokens':0,'seconds':0.,'unknown_usage':0,
        'input_tokens':0,'output_tokens':0,'reasoning_tokens':0,'overshoots':0}
    calls=[];state.before_model_request=lambda:calls.append('attempt')
    result=client._compress_context_segment(ContextSegment('old '*2000,'history'),1000,state)
    assert '[PARTIAL' in result and client.calls==[] and calls==[]


def test_history_archive_recovers_escaped_large_material_without_partial_json(tmp_path):
    archive=HistoryArchive(tmp_path/'history')
    material='\x01'*550000  # Encoded JSON exceeds 3 MiB despite a modest raw source.
    identity=archive.add('escaped source',material)
    reopened=HistoryArchive(tmp_path/'history')
    assert reopened.read(identity,max_chars=1)['content']=='\x01'
    assert reopened.add('escaped source',material)==identity


def test_explicit_wall_deadline_and_existing_approval_wait_semantics(tmp_path,monkeypatch):
    import saiworks.resources as resource_module
    now=[1000.];monkeypatch.setattr(resource_module.time,'time',lambda:now[0])
    clock=Clock();active_cp=TaskCheckpoint();wall_cp=TaskCheckpoint()
    active=BudgetManager(seconds=100,clock=clock,checkpoint=active_cp)
    wall=BudgetManager(seconds=100,clock=clock,checkpoint=wall_cp,hard_deadline=True)
    for budget in (active,wall):
        lease,_=budget.begin('main',max_output=10)
        budget.finish(lease,{'prompt_tokens':1,'completion_tokens':1})
    # Waiting for a user is excluded in normal Runtime; PLE's wall deadline cannot be extended.
    now[0]+=200
    restored_active=BudgetManager(seconds=100,clock=clock,checkpoint=active_cp)
    restored_wall=BudgetManager(seconds=100,clock=clock,checkpoint=wall_cp,hard_deadline=True)
    assert restored_active.remaining()==100
    assert restored_wall.remaining()==0


def test_incremental_raw_cache_does_not_grow_recursive_json_escaping(tmp_path):
    from saiworks.context.reduction import flatten_incremental
    value='An existing conclusion'
    for i in range(30):
        original=json.dumps({'previous_summary':value,'new_conversation':[],
                             'new_observations':[[{'role':'tool','content':f'fact {i} = 10\\n'}]]})
        value=flatten_incremental(original,'prior working set')
    assert len(value)<6000
    assert 'fact 0 = 10' in value and 'fact 29 = 10' in value
    assert value.count('An existing conclusion')==1
