"""Hardware starts only after Enter; changed artifacts fail before device access."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
import wave
from GuideBot.gesture.catalog import Catalog
from GuideBot.runtime.workers.motion_executor import MotionExecutor
from tools.gesture.rehearse_stream_demo import load,main,run

class RehearsalTests(unittest.TestCase):
    def fixture(self,path):
        catalog=Catalog();pcm=bytes(5*32000)
        with wave.open(str(path/'speech.wav'),'wb') as f:f.setparams((1,2,16000,0,'NONE',''));f.writeframes(pcm)
        event=dict(job_id='test',action='B_Open_Hold',start_monotonic=1002.,arrival_monotonic=1003.,end_monotonic=1003.6,timing_mode='semantic_keyframes',core_s=0.,hold_s=.5)
        event['sequence']=MotionExecutor(catalog,mode='simulation',clock=lambda:1000.).sequence(event)
        for name,value in [('summary.json',dict(completed_actions=1,audio_duration_s=5.)),('commands.json',[event]),('provenance.json',dict(playback_origin=1000.,sha256=hashlib.sha256(pcm).hexdigest())),('native-execution.json',[dict(job_id='test',success=True)])]:
            (path/name).write_text(json.dumps(value))
        return catalog
    def test_default_cli_never_constructs_hardware(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);self.fixture(p)
            with patch('sys.argv',['rehearse','--result',str(p)]),patch('tools.gesture.rehearse_stream_demo.subprocess.run',return_value=Mock(returncode=0)),patch('tools.gesture.rehearse_stream_demo.MotionRuntime') as runtime,patch('tools.gesture.rehearse_stream_demo.G1Speaker') as speaker:
                main();runtime.assert_not_called();speaker.assert_not_called()
    def test_enter_gate_can_cancel_without_hardware(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);self.fixture(p)
            with patch('sys.argv',['rehearse','--result',str(p),'--robot']),patch('builtins.input',return_value='cancel'),patch('tools.gesture.rehearse_stream_demo.subprocess.run',return_value=Mock(returncode=0)),patch('tools.gesture.rehearse_stream_demo.MotionRuntime') as runtime,patch('tools.gesture.rehearse_stream_demo.G1Speaker') as speaker:
                main();runtime.assert_not_called();speaker.assert_not_called()
    def test_changed_audio_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);catalog=self.fixture(p)
            audio=bytearray((p/'speech.wav').read_bytes());audio[-1]=1;(p/'speech.wav').write_bytes(audio)
            with self.assertRaisesRegex(ValueError,'fingerprint'):load(p,catalog)
    def test_failed_acquire_still_cleans_up(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);catalog=self.fixture(p)
            with patch('tools.gesture.rehearse_stream_demo.subprocess.run',return_value=Mock(returncode=0)):
                checked=load(p,catalog)
            runtime=Mock();runtime.start.side_effect=RuntimeError('test acquire failed');speaker=Mock()
            with patch('tools.gesture.rehearse_stream_demo.load',return_value=checked):
                with self.assertRaisesRegex(RuntimeError,'test acquire failed'):
                    run(p,catalog,checked,p/'logs',runtime_factory=lambda:runtime,speaker_factory=speaker)
            runtime.stop.assert_called_once();speaker.assert_not_called()

    def test_neutral_sequence_names_are_valid_for_native_parser(self):
        import subprocess
        from drivers.unitree_motion.paths import BUILD,server_arguments
        from tools.gesture.rehearse_stream_demo import neutral_request
        binary=BUILD/'motion_library_server'
        if not binary.exists():self.skipTest('Native binary unavailable')
        catalog=Catalog()
        for job in ['prepare-neutral','finish-neutral']:
            request=neutral_request(catalog,job,1000.)
            command=[str(binary),'--check-sequence','-']+server_arguments()
            valid=subprocess.run(command,input=json.dumps(request['序列']),text=True,capture_output=True)
            self.assertEqual(valid.returncode,0,valid.stderr)
            request['序列']['sequence_name']=job
            invalid=subprocess.run(command,input=json.dumps(request['序列']),text=True,capture_output=True)
            self.assertNotEqual(invalid.returncode,0)
            self.assertIn('invalid sequence_name',invalid.stderr)
            self.assertEqual(request['job_id'],job)
