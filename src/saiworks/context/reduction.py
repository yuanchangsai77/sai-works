"""Deterministic bounded data view, explicitly not a semantic summary."""
import hashlib
import json

POLICY_VERSION = 'incremental-bounded-v1'


def bounded_source(text,limit):
    """Keep stable reference and source-labelled edges; never claim completeness."""
    identity=hashlib.sha256(text.encode('utf-8')).hexdigest()
    prefix=f'[PARTIAL archived history sha256:{identity}; {len(text)} original characters; use runtime_history to retrieve. Not execution evidence.]\n'
    if len(text)<=limit:return text
    if limit<=len(prefix):
        compact=f'[PARTIAL sha256:{identity}]'
        return compact if len(compact)<=limit else '[PARTIAL history; use runtime_history]'[:max(0,limit)]
    room=limit-len(prefix)-len('\n[... omitted middle ...]\n')
    if room<=0:return prefix[:limit]
    head=(room+1)//2;tail=room//2
    return prefix+text[:head]+'\n[... omitted middle ...]\n'+(text[-tail:] if tail else '')


def source_identity(model,label,text):
    return (POLICY_VERSION,model,label,hashlib.sha256(text.encode('utf-8')).hexdigest())
