"""Stable-prefix punctuation windows and bounded long-sentence fallback."""
import unittest
from drivers.timestamps.runtime import ResponseAlignment, text_units

class Backend:
    def __init__(self):self.calls=[]
    def align(self,pcm,labels,final=False):
        self.calls.append((len(pcm)/32000,[u['text'] for u in labels],final))
        count=len(labels) if final else min(len(labels),int(len(pcm)/32000))
        return [dict(u,start=float(i),end=float(i+1)) for i,u in enumerate(labels[:count])],count

class HybridTests(unittest.TestCase):
    def state(self,text='一二三。四五六七八九十'):
        s=ResponseAlignment('r',text=text,hybrid_window=True,window=4,tail=.1,overlap=.3,resync_every=0,final_repair=False)
        s.data.extend(bytes(6*32000))
        s.latest={i:dict(u,index=i,start=float(i),end=float(i+1)) for i,u in enumerate(text_units(text)[:5])}
        s.stable_observations={i:2 for i in s.latest}
        s.latest_starts={i:{k:r[k] for k in ('index','text','text_offset','start')} for i,r in s.latest.items()}
        return s
    def test_punctuation_advances_and_freezes_prefix(self):
        s=self.state();old=dict(s.latest[2]);b=Backend();r=s.update(b)
        self.assertEqual(r['profile']['window_rule'],'punctuation')
        self.assertEqual(r['window_start'],2.)
        self.assertEqual(s.latest[2],old)
        self.assertLess(b.calls[0][0],6.)
    def test_long_sentence_falls_back_at_known_word_boundary(self):
        s=self.state('一二三四五六七八九十');r=s.update(Backend())
        self.assertEqual(r['window_rule'],'bounded_fallback')
        self.assertEqual(r['window_start'],2.)
    def test_final_repairs_tail_without_erasing_prefix(self):
        s=self.state();b=Backend();s.update(b);prefix=dict(s.latest[0]);s.done=True
        r=s.update(b)
        self.assertEqual(r['scope'],'final_window')
        self.assertFalse(r['full_repair'])
        self.assertTrue(b.calls[-1][2])
        self.assertGreater(r['window_start'],0)
        self.assertEqual(s.latest[0],prefix)
        self.assertEqual(len(s.latest),len(text_units(s.text)))
    def test_replacement_text_resets_cursor(self):
        s=self.state();s.update(Backend());s.set_text('全新回复')
        self.assertEqual(s.window_begin,0.)
        self.assertEqual(s.stable_index,-1)
        self.assertFalse(s.latest)

    def test_decimal_point_is_not_a_punctuation_boundary(self):
        s=self.state('3.14个项目继续介绍')
        s.window=100
        r=s.update(Backend())
        self.assertEqual(r['window_rule'],'current_tail')
        self.assertEqual(s.window_begin,0.)

    def test_device_auto_falls_back_and_explicit_cuda_fails(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from drivers.timestamps.runtime import MonotonicBackend
        torch=SimpleNamespace(set_num_threads=lambda n:None,cuda=SimpleNamespace(is_available=lambda:False))
        auto=Mock()
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory)/'model.pt').touch()
            with patch.dict('sys.modules',{'torch':torch,'funasr':SimpleNamespace(AutoModel=auto)}):
                self.assertEqual(MonotonicBackend(directory,device='auto').device,'cpu')
                auto.assert_called_once()
                self.assertEqual(auto.call_args.kwargs['device'],'cpu')
                with self.assertRaisesRegex(RuntimeError,'CUDA is unavailable'):
                    MonotonicBackend(directory,device='cuda:0')

    def test_boundary_conflict_retries_with_more_context(self):
        s=self.state()
        class ContextBackend(Backend):
            def align(self,pcm,labels,final=False):
                rows,count=super().align(pcm,labels,final)
                if labels[0]['text']=='三':
                    rows=[dict(r,start=max(0.,r['start']-.5),end=r['end']-.5) for r in rows]
                return rows,count
        result=s.update(ContextBackend())
        self.assertTrue(result['boundary_retry'])
        self.assertEqual(result['window_rule'],'boundary_retry')
        self.assertTrue(result['ordered'])
