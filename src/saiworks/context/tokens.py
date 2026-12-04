"""Local admission estimates, never presented as provider-observed usage."""
import json
import math


class TokenCounter:
    def __init__(self, tokenizer=None):
        self.tokenizer=tokenizer
        self.ratio=1/3
        self.samples=0

    def text(self,value):
        return json.dumps(value,ensure_ascii=False,separators=(',',':'))

    @property
    def quality(self):
        return 'local_tokenizer' if self.tokenizer else 'calibrated_estimate' if self.samples else 'uncalibrated_estimate'

    def count(self,value):
        text=self.text(value)
        if self.tokenizer is not None:
            result=self.tokenizer(text)
            if type(result)is not int or result<0:raise ValueError('Tokenizer must return a nonnegative integer')
            return result
        # Includes schema, JSON/role framing and an explicit margin. Not an
        # upper-bound proof for arbitrary opaque/multimodal provider fields.
        return math.ceil(len(text.encode('utf-8'))*self.ratio*1.15)+256

    def observe(self,value,usage):
        actual=usage.get('prompt_tokens') if isinstance(usage,dict) else None
        if type(actual)is int and actual>0:
            size=len(self.text(value).encode('utf-8'))
            if size:
                self.ratio=max(self.ratio,actual/size)
                self.samples+=1


def enable_token_context(packager,counter,*,trigger=256000,input_limit=983616,output_reserve=16384):
    if not 0<trigger<input_limit or output_reserve<0 or trigger+output_reserve>=input_limit:
        raise ValueError('Invalid token context limits')
    packager.token_counter=counter
    packager.token_trigger=trigger
    packager.token_input_limit=input_limit-output_reserve
    packager.token_extra={}
