"""Cross-Python PCM transport and migrated main punctuation semantics."""
import unittest
from drivers.timestamps.process_worker import encode_message,decode_message
from drivers.timestamps.runtime import ResponseAlignment,text_units
from tests.test_streaming_timestamps import Backend

class TransportTests(unittest.TestCase):
    def test_roundtrip_pcm_bundle_and_control(self):
        for action,payload in [('audio',b'\x00\xff\x80\x01'),('bundle',dict(audio=bytearray(b'\xff\x00'),text='你好',done=True)),('cancel',None),('stop',None)]:
            message=(action,'r',payload,12.5)
            self.assertEqual(decode_message(encode_message(message)),message)
    def test_main_punctuation_starts_after_last_word_end(self):
        state=ResponseAlignment('r',text='一二三。四五六',punctuation_window=True,tail=.1,resync_every=0,final_repair=False)
        state.data.extend(bytes(5*32000))
        state.latest={i:dict(u,index=i,start=float(i),end=float(i+1)) for i,u in enumerate(text_units(state.text)[:3])}
        state.latest_starts={i:{k:r[k] for k in ('index','text','text_offset','start')} for i,r in state.latest.items()}
        result=state.update(Backend())
        self.assertEqual(result['window_start'],3.)
        self.assertEqual(result['profile']['cursor'],3)
        self.assertEqual(state.latest[0]['start'],0.)
        state.done=True
        result=state.update(Backend())
        self.assertEqual(result['scope'],'final_window')
        self.assertEqual(len(result['timestamps']),6)
        self.assertFalse(result['full_repair'])
    def test_main_punctuation_waits_when_all_words_aligned(self):
        state=ResponseAlignment('r',text='一。',punctuation_window=True,resync_every=0,final_repair=False)
        state.data.extend(bytes(2*32000))
        state.latest={0:dict(index=0,text='一',text_offset=0,start=0.,end=1.)}
        result=state.update(Backend())
        self.assertEqual(result['scope'],'punctuation_wait')
        self.assertFalse(result['profile']['inference_ran'])

    def test_writer_waits_for_consumption_ack_before_next_message(self):
        import threading
        from drivers.timestamps.process_worker import WorkerProcess,LocalQueue
        condition=threading.Condition();written=[]
        class Child:
            alive=True
            def poll(self):return None if self.alive else 0
        child=Child()
        class Input:
            def write(self,line):
                with condition:written.append(line);condition.notify_all()
            def flush(self):pass
        child.stdin=Input()
        incoming=LocalQueue(maxsize=3);outgoing=LocalQueue()
        process=WorkerProcess('unused',incoming,outgoing,'unused','unused',{}, {})
        process.child=child
        incoming.put(('text','r','第一批',1.))
        incoming.put(('text','r','第二批',2.))
        thread=threading.Thread(target=process._write,daemon=True);thread.start()
        try:
            with condition:self.assertTrue(condition.wait_for(lambda:len(written)==1,timeout=1))
            self.assertFalse(process.credit.is_set())
            self.assertEqual(incoming.qsize(),1)
            process.credit.set()
            with condition:self.assertTrue(condition.wait_for(lambda:len(written)==2,timeout=1))
        finally:
            child.alive=False;process.credit.set();thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
