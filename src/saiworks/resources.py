"""Task-owned resource accounting. Model text cannot mutate this ledger."""
from dataclasses import dataclass, field
import math
import json
from functools import wraps
import threading
import time


class ResourceExhausted(RuntimeError):
    def __init__(self, category, reason):
        self.category, self.reason = category, reason
        super().__init__(f'{category} resource budget exhausted: {reason}')


@dataclass(frozen=True)
class BudgetLimits:
    max_requests: int = 512
    max_tokens: int = 2_000_000
    compression_fraction: float = .05
    compression_requests: int = 64
    compression_request_seconds: float = 30.0
    compression_max_output: int = 1024
    main_max_output: int = 16384
    finalization_fraction: float = .05
    finalization_max_seconds: float = 300.0
    memory_operations: int = 256
    finalization_tokens: int = 0
    finalization_requests: int = 0

    def __post_init__(self):
        for name in ('max_requests','max_tokens','compression_requests','compression_max_output','main_max_output','memory_operations'):
            if type(getattr(self,name)) is not int or getattr(self,name)<1:
                raise ValueError('Resource limits must be positive integers')
        if not 0 < self.compression_fraction <= 1 or not 0 <= self.finalization_fraction < 1:
            raise ValueError('Invalid resource fractions')
        if not 0 < self.compression_request_seconds < math.inf or not 0 <= self.finalization_max_seconds < math.inf:
            raise ValueError('Invalid resource deadlines')
        if type(self.finalization_tokens)is not int or not 0<=self.finalization_tokens<self.max_tokens:
            raise ValueError('Finalization tokens must fit inside the total budget')
        if type(self.finalization_requests)is not int or not 0<=self.finalization_requests<self.max_requests:
            raise ValueError('Finalization requests must fit inside the total budget')


class BudgetManager:
    """One shared ledger for all categories, including delegated child work.

    Tokens are reported usage where available, otherwise conservative reserved
    input bytes + output allowance. Unknown usage never becomes a fake zero.
    An upstream overshoot is accounted and blocks later admission; it cannot
    retroactively enforce a remote provider's generation limit.
    """
    def __init__(self, *, seconds=0, limits=None, logger=None, clock=time.monotonic,
                 checkpoint=None,total_seconds=None,hard_deadline=False):
        if type(seconds) not in (int,float) or not math.isfinite(seconds) or seconds<0:
            raise ValueError('Task duration must be a finite nonnegative number')
        if total_seconds is not None and (type(total_seconds) not in (int,float) or not math.isfinite(total_seconds) or total_seconds<0):
            raise ValueError('Task total duration must be finite and nonnegative')
        self.limits=limits or BudgetLimits();self.logger=logger;self.clock=clock
        self.hard_deadline=hard_deadline
        self.started=clock();self.deadline=self.started+seconds if seconds>0 else None
        total=total_seconds if total_seconds is not None else seconds
        self.reserve=min(total*self.limits.finalization_fraction,self.limits.finalization_max_seconds) if total>0 else 0
        self.compression_seconds=total*self.limits.compression_fraction if total>0 else 60.0
        self.rows={};self.lock=threading.RLock();self.checkpoint=checkpoint
        self._leases={};self._next=0;self._persist=None
        if checkpoint is not None:
            raw=checkpoint.runtime_state.get('_resources_v1')
            if raw:
                saved=json.loads(raw)
                if saved.get('version')!=1 or not isinstance(saved.get('rows'),dict):
                    raise ValueError('Invalid saved resource ledger')
                for category,row in saved['rows'].items():
                    if category not in {'main','compression','memory','child','auxiliary'}:
                        raise ValueError('Unknown resource category')
                    template=self._row(category)
                    if not set(row).issubset(template) or set(template)-set(row)-{'estimated_seconds','unknown_reasoning'} or any(type(v) not in (int,float) or not math.isfinite(v) or v<0 for v in row.values()):
                        raise ValueError('Invalid saved resource usage')
                    template.update(row)
                for category,value in saved.get('pending_seconds',{}).items():
                    if category not in self.rows or type(value) not in (int,float) or not math.isfinite(value) or value<0:
                        raise ValueError('Invalid pending resource time')
                    self.rows[category]['estimated_seconds']+=value
                saved_deadline=saved.get('deadline_unix')
                saved_remaining=saved.get('remaining_seconds')
                if saved_deadline is not None and (hard_deadline or saved.get('hard_deadline')):
                    if type(saved_deadline) not in (int,float) or not math.isfinite(saved_deadline):
                        raise ValueError('Invalid saved resource deadline')
                    restored=self.clock()+max(0.,saved_deadline-time.time())
                    self.deadline=min(self.deadline,restored) if self.deadline is not None else restored
                    self.hard_deadline=True
                elif saved_remaining is not None:
                    if type(saved_remaining) not in (int,float) or not math.isfinite(saved_remaining) or saved_remaining<0:
                        raise ValueError('Invalid saved active execution budget')
                    restored=self.clock()+saved_remaining
                    self.deadline=min(self.deadline,restored) if self.deadline is not None else restored

    def remaining(self):
        return max(0.,self.deadline-self.clock()) if self.deadline is not None else math.inf

    @property
    def finalizing(self):
        used=sum(row['tokens'] for row in self.rows.values())
        requests=sum(row['requests'] for key,row in self.rows.items() if key!='memory')
        return ((self.deadline is not None and self.remaining()<=self.reserve)
                or (self.limits.finalization_tokens>0 and used>=self.limits.max_tokens-self.limits.finalization_tokens)
                or (self.limits.finalization_requests>0 and requests>=self.limits.max_requests-self.limits.finalization_requests))

    def _row(self,category):
        return self.rows.setdefault(category,dict(requests=0,tokens=0,seconds=0.,unknown_usage=0,
                                                input_tokens=0,output_tokens=0,reasoning_tokens=0,overshoots=0,estimated_seconds=0.,unknown_reasoning=0))

    def snapshot(self):
        with self.lock:
            return {'version':1,'rows':{k:dict(v) for k,v in self.rows.items()},
                    'remaining_seconds':None if self.deadline is None else self.remaining(),
                    'pending_seconds':{category:sum(lease[4] for lease in self._leases.values() if lease[0]==category and math.isfinite(lease[4])) for category in self.rows},
                    'compression_seconds_limit':self.compression_seconds,'finalization_seconds':self.reserve,
                    'total_tokens':sum(row['tokens'] for row in self.rows.values()),
                    'token_limit':self.limits.max_tokens,'request_limit':self.limits.max_requests,
                    'finalization_tokens':self.limits.finalization_tokens,
                    'finalization_requests':self.limits.finalization_requests,'finalizing':self.finalizing,
                    'hard_deadline':self.hard_deadline,
                    'deadline_unix':time.time()+self.remaining() if self.hard_deadline and self.deadline is not None else None}

    def _event(self,name,**payload):
        if self.checkpoint is not None:
            self.checkpoint.runtime_state['_resources_v1']=json.dumps(self.snapshot(),sort_keys=True)
        if self.logger:self.logger.record(name,payload)
        if self._persist:self._persist(self.snapshot())

    def _check(self,category,estimate):
        if category not in {'main','compression','child','auxiliary'}:
            raise ValueError('Invalid request category')
        row=self._row(category)
        active=sum(lease[4] for lease in self._leases.values() if lease[0]=='compression')
        reason=None
        if self.remaining()<=0:reason='deadline'
        elif sum(r['requests'] for key,r in self.rows.items() if key!='memory')>=self.limits.max_requests:reason='requests'
        elif category in {'compression','child','auxiliary'} and self.finalizing:reason='finalization_reserve'
        elif category=='compression' and row['requests']>=self.limits.compression_requests:reason='compression_requests'
        elif category=='compression' and row['seconds']+row.get('estimated_seconds',0)+active>=self.compression_seconds:reason='compression_time'
        used=sum(r['tokens'] for r in self.rows.values())
        requests=sum(r['requests'] for key,r in self.rows.items() if key!='memory')
        if reason is None and category!='main' and (
            used+estimate>self.limits.max_tokens-self.limits.finalization_tokens
            or requests>=self.limits.max_requests-self.limits.finalization_requests):reason='finalization_reserve'
        if reason is None and used+estimate>self.limits.max_tokens:reason='tokens'
        if reason:
            self._event('budget.denied',category=category,reason=reason,total_tokens=used,
                        prompt_tokens=estimate,token_limit=self.limits.max_tokens)
            raise ResourceExhausted(category,reason)
        return row,active

    def ensure(self,category,*,estimated_input=0,max_output=0):
        with self.lock:self._check(category,max(0,int(estimated_input))+max(0,int(max_output)))

    def begin(self,category,*,estimated_input=0,max_output=0,timeout=None):
        with self.lock:
            estimate=max(0,int(estimated_input))+max(0,int(max_output))
            row,active_compression=self._check(category,estimate)
            duration=min(self.remaining(),timeout if timeout is not None else math.inf)
            if category in {'main','child','auxiliary'}:
                if self.finalizing:duration=min(duration,30.)
                elif self.deadline is not None:duration=min(duration,max(0.,self.remaining()-self.reserve))
            if category=='compression':
                duration=min(duration,self.limits.compression_request_seconds,self.compression_seconds-row['seconds']-row.get('estimated_seconds',0)-active_compression,
                             max(0.,self.remaining()-self.reserve))
            if duration<=0:raise ResourceExhausted(category,'deadline')
            self._next+=1;identity=self._next
            row['requests']+=1;row['tokens']+=estimate;row['unknown_usage']+=1
            self._leases[identity]=(category,self.clock(),estimate,max_output,duration)
            self._event('budget.reserved',category=category,requests=row['requests'],prompt_tokens=estimate,seconds=duration)
            return identity,duration

    def finish(self,identity,usage=None):
        with self.lock:
            category,started,estimate,max_output,_duration=self._leases.pop(identity)
            row=self._row(category);elapsed=max(0.,self.clock()-started);row['seconds']+=elapsed
            usage=usage if isinstance(usage,dict) else {};values=(usage.get('prompt_tokens'),usage.get('completion_tokens'))
            known=all(type(v) is int and v>=0 for v in values)
            if known:
                row['unknown_usage']-=1;row['tokens']+=sum(values)-estimate
                row['input_tokens']+=values[0];row['output_tokens']+=values[1]
                detail=usage.get('completion_tokens_details') or {}
                if not isinstance(detail,dict):detail={}
                reasoning=detail.get('reasoning_tokens')
                if type(reasoning) is int and 0<=reasoning<=values[1]:row['reasoning_tokens']+=reasoning
                else:row['unknown_reasoning']=row.get('unknown_reasoning',0)+1
                if max_output and values[1]>max_output:row['overshoots']+=1
            if not known:row['unknown_reasoning']=row.get('unknown_reasoning',0)+1
            self._event('budget.charged',category=category,seconds=elapsed,known_usage=known,unknown_reasoning=row.get('unknown_reasoning',0),
                        total_tokens=row['tokens'],unknown_usage=row['unknown_usage'],overshoots=row['overshoots'],estimated_seconds=row.get('estimated_seconds',0))

    def memory_operation(self,count=1):
        with self.lock:
            row=self._row('memory')
            if self.remaining()<=0 or row['requests']+count>self.limits.memory_operations:
                raise ResourceExhausted('memory','operations_or_deadline')
            self._next+=1;identity=self._next
            row['requests']+=count;row['unknown_usage']+=1
            self._leases[identity]=('memory',self.clock(),0,0,self.remaining())
            self._event('budget.memory',category='memory',operation_count=count)
            return identity

    def child(self):
        # Child model requests must use this same object, never a fresh allowance.
        return self


def resource_operation(function):
    @wraps(function)
    def call(self,name,arguments):
        budget=getattr(self,'budget',None)
        if budget is None:return function(self,name,arguments)
        operations=arguments.get('operations')
        count=max(1,len(operations)) if name=='notebook_apply' and isinstance(operations,list) else 1
        identity=budget.memory_operation(count)
        try:return function(self,name,arguments)
        finally:budget.finish(identity,{'prompt_tokens':0,'completion_tokens':0,'completion_tokens_details':{'reasoning_tokens':0}})
    return call


class DeadlineCancellation:
    """Cooperative cancellation for private storage and history traversal."""
    def __init__(self,cancellation,budget):self.cancellation,self.budget=cancellation,budget
    def is_set(self):
        return bool(self.cancellation is not None and self.cancellation.is_set()) or self.budget.remaining()<=0
