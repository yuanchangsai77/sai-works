import json

import pytest

from saiworks.context.packager import ContextBudgetExceededError, ContextPackager, ContextSegment


def package(packager, group):
    return packager.package_segments([ContextSegment('rules', 'system', required=True)], [],
        [ContextSegment('task', 'task', required=True)], observation_groups=[group])


@pytest.mark.parametrize('field,value', [
    ('reasoning_content', 'r'*100000),
    ('thinking', [{'text':'r'*100000, 'signature':'opaque-signature'}]),
    ('extra_content', {'google':{'thought_signature':'s'*100000}}),
])
def test_oversized_provider_fields_are_not_silently_sent(field, value):
    packager=ContextPackager(4000)
    group=[{'role':'assistant','content':'short',field:value}]
    messages=package(packager,group)
    assert sum(packager._message_cost(m) for m in messages) <= 4000
    assert not any(field in m for m in messages)
    assert packager.last_stats.omitted_observations == 1


def test_provider_fields_fit_unchanged_and_private_bookkeeping_is_excluded():
    packager=ContextPackager(4000)
    message={'role':'assistant','content':'answer','reasoning_content':'prior reasoning',
             'extra_content':{'google':{'thought_signature':'opaque-signature'}},'_private':'x'*100000}
    messages=package(packager,[message])
    projected=messages[-1]
    assert projected == {k:v for k,v in message.items() if not k.startswith('_')}
    assert packager.last_stats.included_chars == sum(packager._message_cost(m) for m in messages)
    assert message['_private'] == 'x'*100000


def test_signed_tool_exchange_is_not_partially_kept_to_fit():
    group=[{'role':'assistant','content':'','reasoning_content':'r'*100000,
            'tool_calls':[{'id':'one','type':'function','function':{'name':'read_file','arguments':'{}'},
                           'extra_content':{'signature':'must-stay'}}]},
           {'role':'tool','tool_call_id':'one','content':'source\n'+('x'*1000)}]
    messages=package(ContextPackager(4000),group)
    assert not any(m.get('role')=='tool' or m.get('tool_calls') for m in messages)
    assert group[0]['tool_calls'][0]['extra_content']['signature'] == 'must-stay'


def test_required_request_is_never_silently_shortened():
    packager=ContextPackager(4000)
    with pytest.raises(ContextBudgetExceededError):
        packager.package('s'*2000, [], 'u'*3000)


def test_final_projection_guard_rejects_assembly_overflow(monkeypatch):
    packager=ContextPackager(4000)
    original=packager._select_observations
    def corrupted_projection(*args, **kwargs):
        selected,omitted,truncated=original(*args,**kwargs)
        selected.append({'role':'assistant','content':'tiny','reasoning_content':'r'*10000})
        return selected,omitted,truncated
    monkeypatch.setattr(packager,'_select_observations',corrupted_projection)
    with pytest.raises(ContextBudgetExceededError,match='Final projected'):
        package(packager, [{'role':'assistant','content':'small'}])
    assert packager.last_visibility == frozenset()
