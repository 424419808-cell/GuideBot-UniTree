"""Preserve billed usage from either final content or usage-only SSE chunks."""
import json
import unittest
from GuideBot.gesture.catalog import Catalog,make_input
from GuideBot.gesture.planner import Planner

class UsageTests(unittest.TestCase):
    def test_usage_and_resolved_model_survive_stream_parsing(self):
        for usage_only in [False,True]:
            usage=dict(prompt_tokens=123,completion_tokens=7,total_tokens=130,prompt_cache_hit_tokens=100,prompt_cache_miss_tokens=23)
            class Response:
                status_code=200
                def __enter__(self):return self
                def __exit__(self,*args):pass
                def iter_lines(self,**kwargs):
                    packet=dict(model='resolved-fixture',choices=[dict(delta=dict(content='{"actions":[]}'),finish_reason='stop')])
                    if not usage_only:packet['usage']=usage
                    yield 'data: '+json.dumps(packet)
                    if usage_only:yield 'data: '+json.dumps(dict(choices=[],usage=usage))
                    yield 'data: [DONE]'
            class Session:
                def post(inner,*args,**kwargs):
                    self.assertTrue(kwargs['json']['stream_options']['include_usage'])
                    return Response()
            stats=Planner(Catalog(),api_key='fixture',session=Session()).plan(dict(make_input('r','测试文本'),timing_contract='semantic_keyframes'),lambda p:None)
            self.assertEqual(stats['usage'],usage)
            self.assertEqual(stats['response_model'],'resolved-fixture')
