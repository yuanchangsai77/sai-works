"""Token-aware projection without model/network calls."""
import pytest

from saiworks.context.packager import ContextPackager,ContextBudgetExceededError
from saiworks.context.tokens import TokenCounter,enable_token_context
from saiworks.resources import BudgetManager,BudgetLimits,ResourceExhausted


def packager(counter=None,trigger=256000):
    value=ContextPackager(120000)
    enable_token_context(value,counter or TokenCounter(),trigger=trigger)
    return value


def test_old_character_limit_does_not_trigger_summary_below_token_gate():
    value=packager();calls=[]
    history=[{'role':'user','content':'engineering data '*12000},
             {'role':'assistant','content':'retained answer'}]
    from saiworks.context.packager import ContextSegment
    messages=value.package_segments([ContextSegment('system','system',required=True)],history,
        [ContextSegment('request','request',required=True)],compress_segment=lambda *a:calls.append(a) or 'summary')
    assert calls==[] and history[0] in messages
    assert value.last_token_estimate<256000 and not value.last_token_triggered
    assert value.max_chars==120000


def test_large_history_triggers_summary_without_mutating_original():
    value=packager();calls=[]
    from saiworks.context.packager import ContextSegment
    history=[{'role':'user','content':'data '*300000},{'role':'assistant','content':'old answer'}]
    messages=value.package_segments([ContextSegment('system','system',required=True)],history,
        [ContextSegment('request','request',required=True)],compress_segment=lambda *a:calls.append(a) or 'short summary')
    assert value.last_token_triggered and calls
    assert len(history[0]['content'])==1500000
    assert value.last_token_estimate<value.token_input_limit
    assert messages[-1]['content']


def test_schema_and_provider_fields_count_toward_gate():
    value=packager();value.token_extra={'tools':[{'description':'schema '*120000}]}
    with pytest.raises(ContextBudgetExceededError):
        # The actual tools alone exceed the allowance; cannot delete required
        # tools or silently describe this as a successful compact projection.
        value.token_extra={'tools':[{'description':'schema '*500000}]}
        value.package('system',[],'request')


def test_counter_calibrates_upward_but_does_not_claim_exactness():
    counter=TokenCounter();payload={'messages':[{'role':'user','content':'x'*1000}]}
    before=counter.count(payload);counter.observe(payload,{'prompt_tokens':900})
    assert counter.count(payload)>before and counter.count(payload)>=900
    assert counter.quality=='calibrated_estimate'
    counter.observe(payload,{'prompt_tokens':1})
    assert counter.count(payload)>=900
    assert TokenCounter(lambda text:len(text)).quality=='local_tokenizer'
    with pytest.raises(ValueError):TokenCounter(lambda text:-1).count(payload)


def test_token_capacity_is_separate_from_total_admission_budget():
    counter=TokenCounter();payload={'messages':[{'role':'user','content':'data '*20000}]}
    estimate=counter.count(payload)
    assert estimate<256000
    budget=BudgetManager(limits=BudgetLimits(max_tokens=1000))
    with pytest.raises(ResourceExhausted):budget.begin('main',estimated_input=estimate)


def test_auxiliary_work_cannot_spend_final_token_or_request_reserve():
    budget=BudgetManager(limits=BudgetLimits(max_tokens=1000,finalization_tokens=300,max_requests=5,finalization_requests=2))
    with pytest.raises(ResourceExhausted):budget.begin('compression',estimated_input=701)
    lease,_=budget.begin('main',estimated_input=701)
    assert budget.finalizing
    budget.finish(lease,{'prompt_tokens':701,'completion_tokens':0})
    with pytest.raises(ResourceExhausted):budget.begin('auxiliary',estimated_input=1)
    last,_=budget.begin('main',estimated_input=100)
    budget.finish(last,{'prompt_tokens':100,'completion_tokens':0})
    assert budget.snapshot()['total_tokens']==801


def test_legacy_character_mode_is_preserved_for_unconfigured_models():
    value=ContextPackager(4000)
    with pytest.raises(ContextBudgetExceededError):value.package('system',[],'x'*5000)


def test_qwen_default_is_token_aware_without_ple_worker():
    from saiworks.model.client import OpenAICompatibleModelClient
    qwen=OpenAICompatibleModelClient('http://mock.invalid','openai-compatible/qwen3.7-plus')
    assert qwen.prompt_builder.context_packager.token_trigger==256000
    generic=OpenAICompatibleModelClient('http://mock.invalid','unknown-model')
    assert not hasattr(generic.prompt_builder.context_packager,'token_trigger')
