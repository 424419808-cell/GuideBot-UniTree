"""Compact model inputs retain exact frame eligibility and all live candidates."""
import copy
import json
import unittest
from GuideBot.gesture.catalog import Catalog,make_input,messages
from GuideBot.gesture.compact import action_ids,model_view

class CompactTests(unittest.TestCase):
    def test_frame_groups_expand_to_same_constraints_without_mutating_local_data(self):
        c=Catalog();ids=action_ids(c)
        choices={str(i):{name:([0] if j<3 else []) for j,name in enumerate(ids)} for i in [4,5]}
        choices['6']={name:[] for name in ids}
        p=dict(make_input('r','一二三四五六七'),eligible_frame_choices=choices,eligible_quotes=[dict(unit=i,text='五',context='五六七',occurrence=1) for i in [4,5,6]],alignment_anchors=[dict(index=4,start=2.1234)])
        saved=copy.deepcopy(p);v=model_view(p,c)
        expanded={str(unit):{ids[i]:frames for i,frames in g['choices']} for g in v['frame_options'] for unit in g['units']}
        for unit,original in choices.items():
            for name in ids:self.assertEqual(expanded[unit].get(name,[]),original[name])
        self.assertEqual(len(v['frame_options']),2)
        self.assertEqual(v['text'],p['text'])
        self.assertEqual(p,saved)
        self.assertEqual(v['quotes'][0][-1],2.123)
        self.assertIsNone(v['quotes'][1][-1])
    def test_all_live_history_survives_and_old_history_is_bounded(self):
        c=Catalog();history=[dict(action='B_Open_Hold',status='completed',keyframes=[dict(frame=0,unit=i)]) for i in range(20)]
        history += [dict(action='B_Open_Hold',status=status,keyframes=[dict(frame=0,unit=30+i)]) for i,status in enumerate(['waiting','scheduled','committed'])]
        v=model_view(dict(text='全文',existing_actions=history),c)
        self.assertEqual(len(v['existing_actions']),6)
        self.assertEqual([a['status'] for a in v['existing_actions'][-3:]],['waiting','scheduled','committed'])
    def test_same_system_prefix_across_different_runtime_states(self):
        c=Catalog();p=dict(make_input('r','沙盘和沙盘'),timing_contract='semantic_keyframes',input_format='compact_v1')
        a=messages(c,p);p.update(playback_elapsed_s=20.,existing_actions=[dict(action='B_Open_Hold',status='completed')]);b=messages(c,p)
        self.assertEqual(a[0],b[0])
        self.assertNotEqual(a[1],b[1])
        user=json.loads(a[1]['content']);self.assertNotIn('units',user)
        self.assertNotIn('eligible_frame_choices',user)
    def test_legacy_payloads_and_preplan_remain_supported(self):
        c=Catalog();p=dict(make_input('r','文本'),timing_contract='semantic_keyframes')
        self.assertEqual(json.loads(messages(c,p)[1]['content']),p)

    def test_unknown_constraints_are_distinct_from_known_empty_choices(self):
        c=Catalog();p=dict(text='园区',eligible_quotes=[dict(unit=0,text='园',context='园区')])
        unknown=model_view(p,c)
        self.assertEqual(unknown['timing_state'],'pending')
        self.assertEqual(unknown['frame_options'],[])
        p['alignment_anchors']=[dict(index=0,start=4.)]
        p['eligible_frame_choices']={'0':{name:[] for name in action_ids(c)}}
        known=model_view(p,c)
        self.assertEqual(known['timing_state'],'aligned')
        self.assertEqual(known['frame_options'],[dict(units=[0],choices=[])])
