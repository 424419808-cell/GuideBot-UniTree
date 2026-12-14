"""Exercise the same frontend seam used by the Doubao capture worker."""
import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import numpy as np
from GuideBot.conversation.processing.frontend import Frontend
from GuideBot.conversation.providers.doubao.session import audio_settings


class Denoiser:
    def __init__(self): self.calls = self.resets = 0
    def reset(self): self.resets += 1
    def process(self, values):
        self.calls += 1
        return values + 100


class Gain:
    def __init__(self):self.calls=0;self.stats={}
    def process(self,pcm):
        self.calls+=1
        return (np.frombuffer(pcm,'<i2')*2).astype('<i2').tobytes()
    def close(self):pass


class FrontendTests(unittest.TestCase):
    def frontend(self, denoise=False, agc=False, tour=False):
        self.denoiser, self.echo, self.wake = Denoiser(), Mock(), Mock()
        self.wake.detect.return_value = True
        self.echo.stats = {}
        self.echo.process.side_effect = lambda pcm, at: pcm
        self.record = Mock()
        self.listen_denoiser=Denoiser();self.gain=Gain()
        options = dict(listen_denoise=denoise, listen_agc=agc, denoise_model='unused')
        return Frontend(options, tour=tour, wake=self.wake, denoiser=self.denoiser,
                        echo=self.echo, record=self.record,listen_denoiser=self.listen_denoiser,gain=self.gain)

    def test_explicit_raw_mode_in_conversation_and_tour(self):
        for tour in [False, True]:
            for denoise, agc in [(False, False)]:
                with self.subTest(tour=tour, denoise=denoise, agc=agc):
                    f = self.frontend(denoise, agc, tour=tour)
                    try:
                        f.set_mode('listen')
                        source = np.arange(1280, dtype='<i2')
                        frames = [frame for i in range(0, 1280, 256)
                                  for frame in f.process(source[i:i+256].tobytes(), i/16000)]
                        self.assertEqual([len(x) for x in frames], [640]*4)
                        self.assertEqual(b''.join(frames), source.tobytes())
                        self.assertEqual(self.denoiser.calls, 0)
                        self.echo.process.assert_not_called()
                        self.record.assert_not_called()
                        self.wake.detect.assert_not_called()
                    finally: f.close()

    def test_raw_stream_has_no_lost_samples(self):
        source = np.rint(np.sin(np.arange(16000)*.13)*1100).astype('<i2').tobytes()
        f = self.frontend(denoise=False, agc=False)
        try:
            f.set_mode('listen')
            output = b''.join(frame for i in range(0,len(source),512)
                              for frame in f.process(source[i:i+512],i/32000))
            self.assertEqual(output, source)
        finally: f.close()

    def test_listening_denoises_then_agc_with_separate_wake_state_and_no_aec(self):
        for tour in (False,True):
            f=self.frontend(denoise=True,agc=True,tour=tour)
            try:
                f.set_mode('listen')
                source=np.arange(1280,dtype='<i2')
                output=b''.join(frame for i in range(0,len(source),256) for frame in f.process(source[i:i+256].tobytes(),i/16000))
                self.assertEqual(output,((source+100)*2).astype('<i2').tobytes())
                self.assertEqual(self.denoiser.calls,0)
                self.assertEqual(self.listen_denoiser.calls,4)
                self.assertEqual(self.gain.calls,4)
                self.echo.process.assert_not_called()
                self.assertEqual(self.listen_denoiser.resets,0)
            finally:f.close()

    def test_consultant_exit_preserves_listening_denoise(self):
        from GuideBot.task.consultant.wake import configure_exit

        prepared = {'audio': {'listen_denoise': True, 'listen_agc': True}}
        configure_exit(prepared)
        self.assertTrue(prepared['audio']['listen_denoise'])
        self.assertTrue(prepared['audio']['listen_agc'])
        self.assertTrue(prepared['audio']['listen_wake'])

    def test_static_wake_always_denoises_without_agc_or_vad(self):
        f = self.frontend(denoise=False, agc=True)
        try:
            f.set_mode('wake')
            frame, = f.process(bytes(512), 1)
            self.assertTrue(f.detect(frame))
            self.assertEqual(frame, (np.ones(256,dtype='<i2')*100).tobytes())
            self.assertEqual(self.denoiser.calls,1)
            self.echo.process.assert_not_called()
        finally: f.close()

    def test_tour_only_detects_wake_with_valid_playback_and_rejects_stale_frames(self):
        f = self.frontend(denoise=True, agc=True, tour=True)
        try:
            f.set_mode('tour_playback')
            self.assertEqual(f.process(bytes(512), 0, None), [])
            self.echo.process.assert_not_called()
            token = (1,'response')
            frame, = f.process(bytes(512), 1, token)
            self.echo.process.assert_called_once_with(bytes(512), 1)
            self.echo.begin_playback.assert_called_once_with('response')
            self.assertTrue(f.detect(frame,token))
            self.assertFalse(f.detect(frame,(2,'other')))
            self.assertEqual(self.denoiser.calls,0)
            f.set_mode('listen')
            self.assertFalse(f.current(frame,token))
        finally: f.close()

    def test_waiting_reply_skips_aec(self):
        f = self.frontend(denoise=True, agc=True, tour=True)
        try:
            for i in range(5): self.assertEqual(f.process(bytes(512),i,(0,'old')),[])
            self.assertEqual(self.denoiser.calls,0)
            self.echo.process.assert_not_called()
            self.wake.detect.assert_not_called()
        finally: f.close()

    def test_mode_change_and_capture_gap_do_not_join_old_samples(self):
        f = self.frontend()
        try:
            f.set_mode('listen')
            self.assertEqual(f.process(bytes(512),0),[])
            f.set_mode('off'); f.process(bytes(512),1)
            f.set_mode('listen')
            self.assertEqual(f.process(bytes([1])*512,2),[])
            f.reset_capture()
            self.assertEqual(f.process(bytes([2])*512,3),[])
            frame, = f.process(bytes([3])*512,4)
            self.assertEqual(frame,bytes([2])*512+bytes([3])*128)
        finally: f.close()

    def test_options_force_raw_even_with_legacy_environment_switches(self):
        with patch.dict(os.environ, {}, clear=True):
            defaults = audio_settings()
            self.assertFalse(defaults['listen_denoise'])
            self.assertFalse(defaults['listen_agc'])
            self.assertTrue(defaults['wake_words'])
            self.assertTrue(all(isinstance(word, str) and word.strip() for word in defaults['wake_words']))
            for value in ['0', '1', 'maybe']:
                with patch.dict(os.environ, GUIDEBOT_DOUBAO_LISTEN_DENOISE=value,
                                GUIDEBOT_DOUBAO_LISTEN_AGC=value):
                    result = audio_settings()
                    self.assertFalse(result['listen_denoise'])
                    self.assertFalse(result['listen_agc'])


class PlaybackFenceTests(unittest.TestCase):
    def test_estimated_drain_ends_aec_without_shortening_remote_tail_allowance(self):
        import threading,time
        from GuideBot.conversation.playback import StreamingSpeaker
        speaker=StreamingSpeaker(threading.Event(),Mock())
        speaker._processing_stream_id='response'
        speaker._processing_active=True
        speaker._playback_until=time.monotonic()+.1
        self.assertEqual(speaker.processing_token(),(0,'response'))
        speaker.mark_drained('response')
        self.assertIsNone(speaker.processing_token())
        self.assertTrue(speaker.is_playing())


class DuplexFrontendTests(unittest.TestCase):
    def test_duplex_processes_playback_and_fences_reference_generations(self):
        echo = Mock()
        echo.stats = {}
        pcm = bytes(640)
        echo.process.return_value = pcm
        f = Frontend(dict(denoise_model='unused'), tour=False, wake=None,
                     denoiser=Denoiser(), echo=echo, duplex_aec=True)
        self.addCleanup(f.close)
        f.set_mode('duplex')
        idle, = f.process(pcm, 1)
        echo.process.assert_not_called()

        for generation in (1, 2):
            token = (generation, 'reply')
            f.add_reference(pcm, generation + 1, code=0, generation=generation, response_id='reply')
            f.add_reference(pcm, generation + 1.01, code=0, generation=generation, response_id='reply')
            frame, = f.process(pcm, generation + 1.02, token)
            self.assertEqual(len(frame), 640)
            self.assertTrue(f.current(frame, token))
            self.assertFalse(f.current(idle, token))
            f.stop_playback(generation + 1.03)
            idle, = f.process(pcm, generation + 1.04)
            self.assertFalse(f.current(frame, None))
        self.assertEqual(echo.reset_stage.call_count, 2)
        self.assertEqual(echo.process.call_count, 2)
        self.assertEqual(echo.add_reference.call_count, 4)
        self.assertEqual(echo.stop_reference.call_count, 2)
