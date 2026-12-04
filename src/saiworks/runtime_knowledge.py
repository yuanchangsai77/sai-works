"""Task-private structured model state and immutable recoverable history.
Neither store grants external execution authority or verified evidence.
"""
import hashlib
import json
import os
import stat
from pathlib import Path
from uuid import uuid4

from .context.reduction import bounded_source
from .resources import resource_operation
from .notebook import NotebookStore, NotebookLimits, NotebookError, NotebookConflict
from .tools.private_runtime import PrivateRuntimeTool

STATE_FIELDS={'goal','constraints','plan','completed_work','verification_results','unresolved','deliverables'}


class HistoryArchive:
    def __init__(self,root):
        self.root=Path(root)
        self.cancellation=None
        self._known=set()
        if self.root.is_symlink():raise NotebookError('History root is a symlink')
        self.root.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.root.chmod(0o700)

    def add(self,label,content):
        if self.cancellation is not None and self.cancellation.is_set():raise KeyboardInterrupt
        data=content.encode('utf-8');identity=hashlib.sha256(data).hexdigest()
        path=self.root/(identity+'.json')
        if path.is_symlink():raise NotebookError('History artifact is a symlink')
        if path.exists():
            if identity not in self._known:self._read(identity);self._known.add(identity)
            return identity
        if not isinstance(label,str) or len(label)>1024:raise NotebookError('Invalid history label')
        if len(data)>2*1024*1024:raise NotebookError('History item exceeds archival quota')
        files=list(self.root.glob('*.json'))
        encoded=json.dumps({'id':identity,'label':label,'content':content},ensure_ascii=False).encode()
        if len(encoded)>16*1024*1024 or len(files)>=2048 or sum(p.lstat().st_size for p in files)+len(encoded)>128*1024*1024:
            raise NotebookError('History archive quota exhausted; source remains in raw session')
        temporary=self.root/('.'+uuid4().hex+'.tmp')
        fd=os.open(temporary,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
        try:
            with os.fdopen(fd,'wb') as handle:handle.write(encoded);handle.flush();os.fsync(handle.fileno())
            try:os.link(temporary,path)
            except FileExistsError:pass
        finally:temporary.unlink(missing_ok=True)
        directory_fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(directory_fd)
        finally:os.close(directory_fd)
        self._known.add(identity)
        return identity

    def _read(self,identity):
        if self.cancellation is not None and self.cancellation.is_set():raise KeyboardInterrupt
        if not isinstance(identity,str) or len(identity)!=64 or any(c not in '0123456789abcdef' for c in identity):
            raise NotebookError('Invalid history identity')
        path=self.root/(identity+'.json')
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):raise NotebookError('History artifact is not a regular file')
            encoded=handle.read(16*1024*1024+1)
        if len(encoded)>16*1024*1024:raise NotebookError('History artifact exceeds encoded quota')
        try:data=json.loads(encoded)
        except (ValueError,UnicodeError) as error:raise NotebookError('Corrupt history JSON') from error
        if data.get('id')!=identity or hashlib.sha256(data['content'].encode()).hexdigest()!=identity:
            raise NotebookError('Corrupt history artifact')
        return data

    def read(self,identity,offset=0,max_chars=4000):
        if type(offset) is not int or offset<0 or type(max_chars) is not int or not 1<=max_chars<=8000:
            raise NotebookError('Invalid history read bounds')
        data=self._read(identity);text=data['content'];end=min(len(text),offset+max_chars)
        while end>offset and len(json.dumps(text[offset:end],ensure_ascii=False).encode())>12000:
            end=offset+(end-offset)//2
        return {'id':identity,'label':data['label'],'offset':offset,'content':text[offset:end],
                'next_offset':end if end<len(text) else None,'authority':'Historical model/tool data, not current source evidence'}

    def search(self,query,limit=8):
        if not isinstance(query,str) or not 1<=len(query)<=256 or type(limit) is not int or not 1<=limit<=16:
            raise NotebookError('Invalid history search bounds')
        matches=[]
        for path in sorted(self.root.glob('*.json')):
            item=self._read(path.stem);at=item['content'].casefold().find(query.casefold())
            if at>=0:
                matches.append({'id':item['id'],'label':item['label'],'excerpt':item['content'][max(0,at-40):at+160]})
                if len(matches)>=limit:break
        return {'matches':matches,'scope':'Current task archived material only; results may be partial'}


class KnowledgeBinding:
    def __init__(self,root,owner,task,objective,logger,cancellation=None):
        self.logger=logger;self.budget=None;self.feedback=[]
        self.book=NotebookStore(Path(root)/'state',NotebookLimits(max_commits=4096),cancellation=cancellation).bind_task(owner_id=owner,task_id=task)
        self.resource_book=NotebookStore(Path(root)/'resources',NotebookLimits(max_commits=8192),cancellation=cancellation).bind_task(owner_id=owner,task_id=task)
        self.archive=HistoryArchive(Path(root)/'history'/self.book.scope)
        self.initial={'goal':bounded_source(objective,4000),**{k:[] for k in sorted(STATE_FIELDS) if k!='goal'}}
        snapshot=self.book.snapshot()
        if 'initial' not in snapshot['notes']:
            self.book.apply([{'op':'create','id':'initial','body':json.dumps(self.initial,ensure_ascii=False,sort_keys=True)}],
                expected_revision=snapshot['revision'],operation_id='initial-state-v1')
        else:self.initial=json.loads(snapshot['notes']['initial']['body'])
        self.archive.add('original user objective',objective)

    def load_supervision(self):
        note=self.resource_book.snapshot()['notes'].get('supervision')
        return note['body'] if note else None

    def save_supervision(self,state):
        snapshot=self.resource_book.snapshot()
        operation='replace' if 'supervision' in snapshot['notes'] else 'create'
        self.resource_book.apply([{'op':operation,'id':'supervision','body':json.dumps(state,sort_keys=True)}],
            expected_revision=snapshot['revision'],operation_id=uuid4().hex)

    def load_budget(self):
        note=self.resource_book.snapshot()['notes'].get('ledger')
        return note['body'] if note else None

    def save_budget(self,snapshot):
        state=self.resource_book.snapshot()
        operation='replace' if 'ledger' in state['notes'] else 'create'
        self.resource_book.apply([{'op':operation,'id':'ledger','body':json.dumps(snapshot,sort_keys=True)}],
            expected_revision=state['revision'],operation_id=uuid4().hex)

    def state(self):
        snapshot=self.book.snapshot();note=snapshot['notes'].get('state')
        return {'revision':snapshot['revision']-1,'state':json.loads(note['body']) if note else self.initial,
                'authority':'Model-maintained task state; not verified execution, authorization, or completion'}

    def record_result(self,result):
        if not result.success:self.feedback=[{'tool':result.name,'error_code':result.error_code,'message':result.output[:512]}]
        else:self.feedback=[]
        self.logger.record('runtime_state.operation',{'name':result.name,'success':result.success})

    @resource_operation
    def call(self,name,args):
        if name=='runtime_history':
            action=args.get('action')
            if action=='search':
                if set(args)-{'action','query','limit'}:raise NotebookError('Unexpected history search arguments')
                return self.archive.search(args.get('query'),args.get('limit',8))
            if action=='read':
                if set(args)-{'action','id','offset','max_chars'}:raise NotebookError('Unexpected history read arguments')
                return self.archive.read(args.get('id'),args.get('offset',0),args.get('max_chars',4000))
            raise NotebookError('Invalid history action')
        if name!='task_state':raise NotebookError('Unknown internal state operation')
        if args.get('action')=='read':
            if set(args)!={'action'}:raise NotebookError('Read takes only action')
            return self.state()
        if args.get('action')!='update' or set(args)!={'action','expected_revision','changes'}:
            raise NotebookError('Update requires action, expected_revision and changes')
        before=self.state()
        if type(args['expected_revision']) is not int or args['expected_revision']!=before['revision']:
            raise NotebookConflict('Task state revision changed')
        changes=args['changes']
        if not isinstance(changes,dict) or not changes or set(changes)-STATE_FIELDS:
            raise NotebookError('Unknown or empty task state changes')
        for key,value in changes.items():
            if key=='goal':valid=isinstance(value,str) and len(value)<=4000
            else:valid=isinstance(value,list) and len(value)<=16 and all(isinstance(v,str) and len(v)<=512 for v in value)
            if not valid:raise NotebookError('Task state field exceeds its bounds')
        value={**before['state'],**changes};body=json.dumps(value,ensure_ascii=False)
        if len(body.encode())>24000:raise NotebookError('Task state total quota exceeded')
        op='create' if before['revision']==0 else 'replace'
        self.book.apply([{'op':op,'id':'state','body':body}],expected_revision=before['revision']+1,operation_id=uuid4().hex)
        return self.state()

    def project(self,session):
        # Archive immutable groups independently; no workspace revision invalidation.
        for group in session.model_history:
            self.archive.add('model/tool exchange',json.dumps(group,ensure_ascii=False,sort_keys=True,default=lambda value: value.payload()))
        value=self.state();value['recent_errors']=self.feedback
        value['trusted_checkpoint']={'artifacts':session.checkpoint.artifacts,
            'evidence':[{'kind':e.kind,'producer':e.producer,'artifact_refs':e.artifact_refs} for e in session.checkpoint.evidence],
            'blockers':[b.summary for b in session.checkpoint.blockers]}
        text='Current task state, separate from Notebook and history; model fields are self-reports:\n'+json.dumps(value,ensure_ascii=False)
        self.logger.record('runtime_state.projection',{'revision':value['revision'],'chars':len(text)})
        return text


def install_knowledge_tools(registry,binding):
    schemas={
        'task_state':{'action':{'type':'string','enum':['read','update']},
            'expected_revision':{'type':'integer','minimum':0},'changes':{'type':'object','properties':{
                key:({'type':'string','maxLength':4000} if key=='goal' else {'type':'array','maxItems':16,'items':{'type':'string','maxLength':512}})
                for key in STATE_FIELDS},'additionalProperties':False}},
        'runtime_history':{'action':{'type':'string','enum':['search','read']},'query':{'type':'string','minLength':1,'maxLength':256},
            'limit':{'type':'integer','minimum':1,'maximum':16},'id':{'type':'string','pattern':'^[0-9a-f]{64}$'},
            'offset':{'type':'integer','minimum':0},'max_chars':{'type':'integer','minimum':1,'maximum':8000}}}
    for name,properties in schemas.items():
        old=registry._tools.get(name)
        if old is not None:
            if not isinstance(old,PrivateRuntimeTool):raise RuntimeError('Private runtime tool name collision')
            registry.unregister(name)
        description=('Read/update your task-private structured goal, constraints, plan, completed_work, verification_results, unresolved and deliverables. '
            'Updates require expected_revision and changes; claims never replace trusted evidence.') if name=='task_state' else (
            'Search/read immutable current-task history. Historical data is not current external evidence; use source tools for freshness.')
        registry.register(PrivateRuntimeTool(binding,name,description,properties,('action',)))
