"""Online references, transactional replacement and fixed-end catch-up."""
import unittest
from GuideBot.gesture.catalog import Catalog, units_for
from GuideBot.gesture.planner import bind_quotes, ActionStream
from GuideBot.gesture.scheduler import Scheduler
from GuideBot.gesture.timing import compile_intent

class OnlineReplanningTests(unittest.TestCase):
    def setUp(self):
        self.catalog = Catalog()
        self.now = 100.
        self.events = []
        self.scheduler = Scheduler(self.catalog, lambda kind, **kw:self.events.append((kind,kw)), clock=lambda:self.now)
        self.scheduler.text('r','视觉语音')
        self.scheduler.playback('r',100.)
        reply = self.scheduler.replies['r']
        self.scheduler.alignment('r',dict(version=1,anchors=[dict(index=i,start=8.+i,
            text=u['text'],text_offset=u['text_offset']) for i,u in enumerate(reply.units)]))

    def add(self, name, request, hold=0):
        asset=self.catalog.assets[name]
        plan=self.catalog.validate(dict(action=name,keyframes=[dict(frame=asset['frames']-1,unit=2)],hold_s=hold),range(4),[])
        self.scheduler.add('r',plan,self.scheduler.replies['r'].units,request)

    def test_exact_repeated_quote_and_no_fuzzy_match(self):
        row=dict(action='R_Upright_Split',keyframes=[dict(frame=1,quote=dict(text='视觉',occurrence=2))])
        bound=bind_quotes(row,'视觉和视觉')
        self.assertEqual(bound['keyframes'][0]['unit'],3)
        with self.assertRaisesRegex(ValueError,'quote_not_found'):
            bind_quotes(row,'视觉')

    def test_complete_object_released_before_array_end(self):
        parser=ActionStream()
        self.assertEqual(parser.feed('{"actions":[{"action":"A"'),[])
        self.assertEqual(parser.feed('}'),[dict(action='A')])
        parser.feed(']}')
        parser.finish()

    def test_feasible_replacement_and_committed_lock(self):
        self.add('R_Upright_Split',1)
        self.scheduler.tick()
        old=self.scheduler.replies['r'].jobs[0]
        self.add('B_Open_Hold',2)
        self.assertEqual(old.status,'scheduled')
        alternative=self.scheduler.replies['r'].jobs[-1]
        self.scheduler.tick()
        self.assertIn(alternative.status,{'waiting','scheduled'})
        selected=next(j for j in self.scheduler.replies['r'].jobs if j.status=='scheduled')
        self.now=100.+selected.timing['start_s']
        self.scheduler.tick()
        self.assertEqual(selected.status,'committed')
        count=len(self.scheduler.replies['r'].jobs)
        self.add('L_Short_Nudge',3)
        self.assertEqual(len(self.scheduler.replies['r'].jobs),count)

    def test_infeasible_replacement_keeps_old_candidate(self):
        self.add('B_Open_Hold',1)
        old=self.scheduler.replies['r'].jobs[0]
        self.now=108.5
        self.add('B_Single_Emphasis',2)
        self.scheduler.tick()
        self.assertEqual(old.status,'scheduled')
        self.assertEqual(self.scheduler.replies['r'].jobs[-1].status,'skipped')

    def test_late_command_finishes_at_original_end(self):
        self.add('R_Upright_Split',1,hold=1.)
        self.scheduler.tick()
        job=self.scheduler.replies['r'].jobs[0]
        end=job.timing['end_s']
        self.now=100.+job.timing['start_s']+.2
        self.scheduler.tick()
        self.assertEqual(job.status,'committed')
        self.assertEqual(job.timing['end_s'],end)
        command=[kw for kind,kw in self.events if kind=='gesture.command'][-1]
        self.assertAlmostEqual(command['start_monotonic']+1+command['core_s']+command['hold_s'],100.+end)

    def test_quote_sse_callback_precedes_stream_completion(self):
        import json
        from GuideBot.gesture.planner import Planner
        from GuideBot.gesture.catalog import make_input
        received=[]
        row=dict(action='R_Upright_Split',keyframes=[dict(frame=1,quote=dict(text='语音',occurrence=1))])
        outer=self
        class Response:
            status_code=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def iter_lines(self,**kwargs):
                prefix='{"actions":['+json.dumps(row,ensure_ascii=False)
                yield 'data: '+json.dumps(dict(choices=[dict(delta=dict(content=prefix))]))
                outer.assertEqual(len(received),1)
                yield 'data: '+json.dumps(dict(choices=[dict(delta=dict(content=']}'),finish_reason='stop')]))
                yield 'data: [DONE]'
        class Session:
            def post(self,*args,**kwargs):return Response()
        payload=dict(make_input('r','视觉语音'),timing_contract='semantic_keyframes')
        Planner(self.catalog,api_key='fixture',session=Session()).plan(payload,received.append)
        self.assertEqual(received[0].arrival_unit,2)

    def test_compressed_command_passes_executor_without_moving_end(self):
        from GuideBot.runtime.workers.motion_executor import MotionExecutor
        self.add('R_Upright_Split',1,hold=1.)
        self.scheduler.tick()
        job=self.scheduler.replies['r'].jobs[0]
        self.now=100.+job.timing['start_s']+.2
        self.scheduler.tick()
        command=[kw for kind,kw in self.events if kind=='gesture.command'][-1]
        result=MotionExecutor(self.catalog,clock=lambda:self.now).sequence(command)
        self.assertEqual(result['end_monotonic'],command['end_monotonic'])

    def test_online_planning_can_start_before_alignment(self):
        from GuideBot.gesture.service import planning_anchors
        reply=self.scheduler.replies['r']
        reply.anchors={}
        self.assertEqual(planning_anchors(reply,self.now,revisit_pending=True),[0,1,2,3])
        reply.anchors={0:dict(start=0.),1:dict(start=1.)}
        self.assertEqual(planning_anchors(reply,self.now,revisit_pending=True),[2,3])
