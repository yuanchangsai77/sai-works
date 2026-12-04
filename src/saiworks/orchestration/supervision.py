"""Bounded observation-to-guidance interventions; no autonomous model calls."""
import json
from collections import Counter
from pathlib import Path

from .progress import DefaultProgressPolicy
from ..observations import fingerprint,observation_for


class RuntimeSupervisor:
    def __init__(self,session,logger):
        self.session,self.logger=session,logger
        self.knowledge=getattr(getattr(session,'notebook',None),'knowledge',None)
        raw=(self.knowledge.load_supervision() if self.knowledge is not None else None) or session.checkpoint.runtime_state.get('_supervisor_v1')
        self.state=json.loads(raw) if raw else {'version':1,'issued':[],'stalled':0,'pending':None,'guidance':[]}
        if self.state.get('version')!=1 or not isinstance(self.state.get('issued'),list):
            raise ValueError('Invalid runtime supervision snapshot')

    def _save(self):
        self.session.checkpoint.runtime_state['_supervisor_v1']=json.dumps(self.state)
        self.session.supervision_context='\n'.join(self.state['guidance'])
        if self.knowledge is not None:self.knowledge.save_supervision(self.state)

    def intervene(self,code,condition,action):
        # At most four messages over the whole task, never a repair model loop.
        limit=4 if code=='DEADLINE_APPROACHING' else 3
        if code in self.state['issued'] or len(self.state['issued'])>=limit:return
        self.state['issued'].append(code);self.state['pending']=code
        self.state['guidance'].append(f'{code}: {action}')
        self.logger.record('supervisor.intervention',{'code':code,'condition':condition,'action':'bounded_guidance',
                                                     'intervention_count':len(self.state['issued']),
                                                     'threshold':10 if code=='NO_OBSERVABLE_PROGRESS' else 5 if code in {'REPEATED_TOOL_CALL','REPEATED_TOOL_FAILURE'} else 3 if code=='REPEATED_TASK_INSTRUCTION_READ' else 1})
        self._save()

    def before_request(self):
        budget=self.session.budget
        if budget and budget.finalizing:
            self.intervene('DEADLINE_APPROACHING','task remaining <= finalization reserve',
                'Use the remaining execution window to produce and verify required deliverables. Do not start new delegated work or optional summaries. Report any missing work honestly.')
        if budget:
            row=budget.rows.get('compression',{})
            if row.get('seconds',0)+row.get('estimated_seconds',0)>=budget.compression_seconds or row.get('requests',0)>=budget.limits.compression_requests:
                self.intervene('COMPACTION_BUDGET_EXCEEDED','trusted compression ledger reached configured limit',
                    'Auxiliary summaries are disabled by budget. Use current task state, retained observations and runtime_history only when necessary; continue the engineering work.')
        if budget and (sum(r['tokens'] for r in budget.rows.values())>=.85*budget.limits.max_tokens or
                       sum(r['requests'] for key,r in budget.rows.items() if key!='memory')>=.85*budget.limits.max_requests):
            self.intervene('RESOURCE_BUDGET_WARNING','trusted ledger >= 85 percent of token or request admission budget',
                'Prioritize existing deliverables and verification before resource admission is exhausted. Report missing work explicitly; do not replace evidence with task-state claims.')
        self._save()

    def timeout(self):
        self.intervene('MODEL_REQUEST_TIMEOUT','a model transport timeout was observed',
                       'A model request timed out. Preserve existing work; retries remain subject to the shared task budget. Do not repeat successful external side effects.')

    def after_turn(self,results,previous,done=False):
        progress=DefaultProgressPolicy.has_new_observation(results,previous)
        if self.state['pending']:
            self.logger.record('supervisor.effect',{'code':self.state['pending'],'observed_progress':progress,
                'model_declared_done':bool(done),'causality':'not_established',
                'artifact_count':len(self.session.checkpoint.artifacts),'evidence_count':len(self.session.checkpoint.evidence)})
            self.state['pending']=None
        self.state['stalled']=0 if progress else self.state['stalled']+1
        if self.state['stalled']>=10 and not done:
            self.intervene('NO_OBSERVABLE_PROGRESS','10 consecutive completed turns without a new trusted external observation',
                'No new external result is observable. Reassess the approach and unresolved work, then choose a useful calculation, deliverable or validation step. Reasoning progress may be unobserved; this is not a command to invent files.')
        known=Counter()
        for result in [*previous,*results]:
            record=observation_for(result)
            if not result.success or record is None or record.control:continue
            known[(record.tool,record.request_key,record.body_hash)]+=1
        task_reads=[r for result in [*previous,*results] if (r:=observation_for(result)) is not None
                    and not r.control and Path(r.target).name in {'task.md','instruction.md'}]
        task_keys={(r.tool,r.request_key,r.body_hash) for r in task_reads}
        if any(known.get(key,0)>=3 for key in task_keys) and not progress and not done:
            self.intervene('REPEATED_TASK_INSTRUCTION_READ','task instruction source observed at least three times without new observation this turn',
                'Repeated instruction reads are observable. Check whether key constraints are retained in task_state; use current-task history when sufficient, and reread the source when freshness or missing details require it.')
        external=[r for r in [*previous,*results] if not r.metadata.get('_notebook_control')]
        failed=external[-5:]
        if len(failed)==5 and all(not r.success for r in failed) and len({(r.name,r.error_code) for r in failed})==1 and not done:
            self.intervene('REPEATED_TOOL_FAILURE','five consecutive same-tool/error-code external failures',
                'The same tool error is recurring. Reassess parameters and environment; choose a different recovery or report the blocker. Existing permissions and resource limits remain in force.')
        repeated=any(n>=5 for n in known.values())
        if repeated and not progress and not done:
            self.intervene('REPEATED_TOOL_CALL','same tool/request/body observed at least five times without new observation this turn',
                'Repeated results are available in history. Reuse known information or runtime_history when sufficient; reread external sources when freshness or a missing range is necessary. Choose the next step yourself.')
        self._save()
