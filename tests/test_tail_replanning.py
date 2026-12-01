"""Playback progress must trigger planning even after final alignment."""
import tempfile
import unittest
from unittest.mock import Mock,patch
from GuideBot.gesture.catalog import Catalog
from GuideBot.gesture.service import GestureService,PlanningReply,repeated_quotes

class TailTests(unittest.TestCase):
    def setup_service(self,d):
        s=GestureService(d,catalog=Catalog(),planner=Mock());s.pool=Mock()
        s.pool.submit.return_value.done.return_value=True
        text='园区展览设施介绍'
        s.scheduler.text('r',text);s.scheduler.playback('r',100.)
        reply=s.scheduler.replies['r']
        s.scheduler.alignment('r',dict(version=1,anchors=[dict(index=i,text=u['text'],text_offset=u['text_offset'],start=30.+i*2) for i,u in enumerate(reply.units)]))
        s.replies['r']=PlanningReply(text=text,complete=True,submitted_text=text,submitted_complete=True,submitted_version=1,submitted_at=100.)
        return s
    def test_final_version_does_not_block_progress_replanning_and_rate_limit(self):
        with tempfile.TemporaryDirectory() as d:
            s=self.setup_service(d)
            with patch('GuideBot.gesture.service.time.monotonic',return_value=120.):s._plan_due()
            self.assertEqual(s.pool.submit.call_count,1)
            s.replies['r'].in_flight=False
            with patch('GuideBot.gesture.service.time.monotonic',return_value=120.2):s._plan_due()
            self.assertEqual(s.pool.submit.call_count,1)
            with patch('GuideBot.gesture.service.time.monotonic',return_value=124.):s._plan_due()
            self.assertEqual(s.pool.submit.call_count,2)
            self.assertEqual(s.scheduler.replies['r'].version,1)
    def test_repeated_phrase_uses_full_text_occurrence(self):
        from GuideBot.gesture.catalog import units_for
        text='沙盘在这里，后面还有沙盘和企业展示墙。'
        units=units_for(text);offset=text.rfind('沙盘');index=next(i for i,u in enumerate(units) if u['text_offset']==offset)
        refs=repeated_quotes(text,units,[index])
        self.assertIn(dict(text='沙盘',occurrence=2,unit=index,text_offset=offset),refs)
    def test_unproductive_requests_back_off(self):
        with tempfile.TemporaryDirectory() as d:
            s=self.setup_service(d);state=s.replies['r'];state.submitted_at=118.;state.unproductive=2
            with patch('GuideBot.gesture.service.time.monotonic',return_value=120.):s._plan_due()
            s.pool.submit.assert_not_called()
            with patch('GuideBot.gesture.service.time.monotonic',return_value=125.):s._plan_due()
            s.pool.submit.assert_called_once()

    def test_startup_empty_results_do_not_wait_six_seconds(self):
        with tempfile.TemporaryDirectory() as d:
            s=self.setup_service(d);state=s.replies['r']
            state.unproductive=2;state.submitted_at=102.;state.first_request_at=100.
            with patch('GuideBot.gesture.service.time.monotonic',return_value=103.):s._plan_due()
            s.pool.submit.assert_not_called()
            with patch('GuideBot.gesture.service.time.monotonic',return_value=103.6):s._plan_due()
            s.pool.submit.assert_called_once()
            self.assertTrue(s.pool.submit.call_args.args[3]['startup_planning'])

    def test_startup_ends_for_near_action_but_not_waiting_or_far_target(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            s=self.setup_service(d);r=s.scheduler.replies['r'];state=s.replies['r']
            j=SimpleNamespace(status='waiting',timing=None);r.jobs=[j]
            self.assertTrue(s.startup_planning(r,state,102.))
            j.status='scheduled';j.timing=dict(start_s=10.,deadline_s=12.)
            self.assertTrue(s.startup_planning(r,state,102.))
            j.timing=dict(start_s=4.,deadline_s=6.)
            self.assertFalse(s.startup_planning(r,state,102.))
            j.status='completed'
            self.assertFalse(s.startup_planning(r,state,102.))

    def test_startup_fast_retry_is_bounded_even_with_no_audio(self):
        with tempfile.TemporaryDirectory() as d:
            s=self.setup_service(d);r=s.scheduler.replies['r'];state=s.replies['r']
            self.assertFalse(s.startup_planning(r,state,108.))
            r.playback_origin=None;state.first_request_at=100.
            self.assertFalse(s.startup_planning(r,state,108.))
