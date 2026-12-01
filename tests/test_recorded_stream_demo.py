"""Historical PCM reconstruction preserves recorded arrival timing and completeness."""
import json
from pathlib import Path
import tempfile
import unittest
import wave
from tools.gesture.stream_recorded_demo import load_recording

class RecordedDemoTests(unittest.TestCase):
    def create(self,root):
        events=[dict(type='response.audio_transcript.delta',response_id='r',elapsed=10.,delta='你'),
            dict(type='response.audio_transcript.delta',response_id='r',elapsed=10.01,delta='好'),
            dict(type='response.audio.delta',response_id='r',elapsed=10.1,audio_bytes=240),
            dict(type='response.audio.delta',response_id='r',elapsed=10.105,audio_bytes=240),
            dict(type='response.audio_transcript.done',response_id='r',elapsed=10.11,transcript='你好'),
            dict(type='response.audio.done',response_id='r',elapsed=10.12)]
        (root/'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
        (root/'audio-index.jsonl').write_text(json.dumps(dict(track='speaker',response_id='r',sample_offset=0,samples=160)))
        pcm=b'\x01\x02'*160
        with wave.open(str(root/'speaker-16k.wav'),'wb') as f:f.setparams((1,2,16000,0,'NONE',''));f.writeframes(pcm)
        return events,pcm
    def test_resample_cursor_preserves_all_pcm_and_arrival_times(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);_,pcm=self.create(root)
            audio,text,items,offset=load_recording(root,'r')
            packets=[p for _,k,p in items if k=='audio']
            self.assertEqual(audio,pcm)
            self.assertEqual(b''.join(packets),pcm)
            self.assertEqual([len(p) for p in packets],[160,160])
            self.assertAlmostEqual(offset,.1)
            self.assertEqual(text,'你好')
    def test_truncated_speaker_audio_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);events,_=self.create(root)
            events.append(dict(type='client.playback.stopped',response_id='r',elapsed=11.,received_ms=1000,submitted_ms=500))
            (root/'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
            with self.assertRaisesRegex(ValueError,'incomplete'):load_recording(root,'r')
    def test_inconsistent_transcript_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);events,_=self.create(root)
            events[-2]['transcript']='不同文字'
            (root/'events.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
            with self.assertRaisesRegex(ValueError,'Text delta mismatch'):load_recording(root,'r')
