"""Candidate recovery, interval optimization, hysteresis and dynamic lead."""
import tempfile
import unittest
from types import SimpleNamespace
from GuideBot.gesture.catalog import Catalog
from GuideBot.gesture.scheduler import Scheduler
from GuideBot.gesture.selection import select
from GuideBot.gesture.service import GestureService

class CandidateTests(unittest.TestCase):
    def test_global_selection_can_choose_three_shorter_expressions(self):
        def item(name,start,end,status='waiting'):
            job=SimpleNamespace(id=name,status=status,plan=SimpleNamespace(action='R_Short_Nudge',parameters={'keyframes':[{}]}))
            return job,dict(start_s=start,deadline_s=end)
        long=item('long',2,8,'scheduled')
        candidates=[long,item('a',2,4),item('b',4,6),item('c',6,8)]
        self.assertEqual(select(candidates,[],None,0),{'a','b','c'})
        self.assertEqual(select(candidates,[dict(start_s=4,deadline_s=6)],None,0),{'a','c'})
    def test_small_gain_does_not_churn_existing_selection(self):
        def item(name,end,status):
            return SimpleNamespace(id=name,status=status,plan=SimpleNamespace(action='L_Forward_Point',parameters={'keyframes':[{}]})),dict(start_s=2,deadline_s=end)
        self.assertEqual(select([item('old',4,'scheduled'),item('new',3.9,'waiting')],[],None,0),{'old'})
    def test_deferred_candidate_recovers_after_other_alignment_becomes_infeasible(self):
        catalog=Catalog();events=[];now=[100.]
        s=Scheduler(catalog,lambda kind,**kw:events.append((kind,kw)),clock=lambda:now[0])
        s.text('r','视觉语音');s.playback('r',100.);reply=s.replies['r']
        def align(version,times):
            s.alignment('r',dict(version=version,anchors=[dict(index=i,start=t,text=reply.units[i]['text'],text_offset=reply.units[i]['text_offset']) for i,t in enumerate(times)]))
        align(1,[8.,9.5,10.,12.])
        last=catalog.assets['R_Upright_Split']['frames']-1
        a=catalog.validate(dict(action='R_Upright_Split',keyframes=[dict(frame=0,unit=0),dict(frame=last,unit=1)]),range(4),[])
        b=catalog.validate(dict(action='B_Open_Hold',keyframes=[dict(frame=0,unit=2)]),range(4),[])
        s.add('r',a,reply.units,1);s.add('r',b,reply.units,1);s.tick()
        self.assertEqual(reply.jobs[0].status,'scheduled')
        self.assertEqual(reply.jobs[1].status,'waiting')
        self.assertTrue(any(kind=='gesture.deferred' for kind,_ in events))
        align(2,[9.49,9.5,10.,12.]);s.tick()
        self.assertEqual(reply.jobs[1].status,'scheduled')
        self.assertEqual(len(reply.jobs),2)
    def test_dynamic_lead_uses_complete_object_latency_and_is_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            service=GestureService(d,catalog=Catalog(),planner=SimpleNamespace())
            self.assertEqual(service.planning_lead(),1.5)
            service.latency_samples=[1.,1.2,1.4,2.]
            self.assertAlmostEqual(service.planning_lead(),2.2)
            service.latency_samples=[20.]
            self.assertEqual(service.planning_lead(),4.)

    def test_expired_deferred_candidate_is_eventually_removed(self):
        catalog=Catalog();now=[100.]
        s=Scheduler(catalog,lambda *a,**k:None,clock=lambda:now[0])
        s.text('r','视觉语音');s.playback('r',100.);reply=s.replies['r']
        s.alignment('r',dict(version=1,anchors=[dict(index=i,start=t,text=u['text'],text_offset=u['text_offset']) for i,(u,t) in enumerate(zip(reply.units,[8.,9.5,10.,12.]))]))
        last=catalog.assets['R_Upright_Split']['frames']-1
        for name,frames in [('R_Upright_Split',[dict(frame=0,unit=0),dict(frame=last,unit=1)]),('B_Open_Hold',[dict(frame=0,unit=2)])]:
            s.add('r',catalog.validate(dict(action=name,keyframes=frames),range(4),[]),reply.units,1)
        s.tick();self.assertEqual(reply.jobs[1].status,'waiting')
        now[0]=111.;s.tick()
        self.assertEqual(reply.jobs[1].reason,'candidate_window_expired')
        self.assertEqual(reply.jobs[1].status,'skipped')

    def test_candidate_pool_has_a_bounded_size(self):
        catalog=Catalog();events=[]
        s=Scheduler(catalog,lambda kind,**kw:events.append((kind,kw)))
        s.text('r','视觉语音');reply=s.replies['r']
        for i in range(25):
            plan=catalog.validate(dict(action='B_Open_Hold',keyframes=[dict(frame=0,unit=2)],hold_s=i*.01),range(4),[])
            s.add('r',plan,reply.units,i)
        self.assertEqual(len(reply.jobs),24)
        self.assertEqual(events[-1][1]['reason'],'candidate_pool_full')

    def test_planner_rejects_known_frame_without_enough_lead(self):
        import json
        from GuideBot.gesture.catalog import make_input
        from GuideBot.gesture.planner import Planner
        row=dict(action='R_Upright_Split',keyframes=[dict(frame=1,quote=dict(text='视觉',occurrence=1))])
        class Response:
            status_code=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def iter_lines(self,**kwargs):
                yield 'data: '+json.dumps(dict(choices=[dict(delta=dict(content=json.dumps(dict(actions=[row]))),finish_reason='stop')]))
                yield 'data: [DONE]'
        class Session:
            def post(self,*args,**kwargs):return Response()
        catalog=Catalog();plans=[]
        payload=dict(make_input('r','视觉语音'),timing_contract='semantic_keyframes',eligible_frame_choices={'0':{'R_Upright_Split':[0]}})
        result=Planner(catalog,api_key='fixture',session=Session()).plan(payload,plans.append)
        self.assertFalse(plans)
        self.assertEqual(result['invalid_reasons'],['insufficient_planning_lead_for_frame'])

    def test_diagnostics_distinguish_deferred_from_terminal_skip(self):
        import json
        from pathlib import Path
        from GuideBot.gesture.diagnostics import DialogueSummary
        with tempfile.TemporaryDirectory() as d:
            summary=DialogueSummary(d)
            for kind in ['gesture.planned','gesture.deferred','gesture.scheduled','gesture.command','gesture.completed']:
                summary.observe(dict(kind=kind,response_id='r',job_id='r:0',monotonic=1.))
            row=json.loads((Path(d)/'gesture-summary.json').read_text())['responses'][0]
            self.assertEqual(row['candidate_states']['r:0'],'completed')
            self.assertEqual(len(row['deferred']),1)
            self.assertFalse(row['skipped'])
