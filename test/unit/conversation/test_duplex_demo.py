import asyncio
import base64
import json
import queue
import threading
import unittest
from unittest.mock import Mock

from GuideBot.task.duplex_demo.session import DemoSession


class DemoTests(unittest.IsolatedAsyncioTestCase):
    async def test_opening_and_two_questions_share_transport(self):
        session = DemoSession.__new__(DemoSession)
        session.narration = '大家好，我是小波。'
        session.opening_requested = False
        session.stopping = threading.Event()
        session.microphone_suspended = threading.Event()
        session.input_queue = queue.Queue()
        session.stats = {'uploaded_bytes': 0}
        session.audio_mode = 'off'
        session._set_audio_mode = lambda mode: setattr(session, 'audio_mode', mode)
        session._record_frontend = Mock()
        session._audio_trace = Mock()
        session.speaker = Mock()
        session.speaker.pending_response_ids.return_value = ()
        session.speaker.is_playing.return_value = False
        session.frontend = Mock()
        session.frontend.current.return_value = True
        events = asyncio.Queue()
        sent = []
        audio = bytes(640)

        def answer(rid):
            for event in (
                dict(type='response.created', response_id=rid),
                dict(type='response.output_audio.delta', response_id='stale',
                     delta=base64.b64encode(audio).decode()),
                dict(type='response.output_audio.delta', response_id=rid,
                     delta=base64.b64encode(audio).decode()),
                dict(type='response.output_audio.done', response_id=rid),
            ):
                events.put_nowait(json.dumps(event))

        async def send(message):
            event = json.loads(message)
            sent.append(event)
            if event['type'] == 'speech_text_buffer.commit':
                answer('opening')
            elif event['type'] == 'input_audio_buffer.append':
                events.put_nowait(json.dumps(dict(type='input_audio_buffer.committed')))
                answer('answer-' + str(len(sent)))

        def report(kind, _message):
            if kind == 'demo.listening':
                if session.speaker.finish.call_count == 3:
                    session.stopping.set()
                else:
                    session.input_queue.put_nowait(audio)

        session.report = report
        ws = Mock(send=send, recv=events.get)
        await asyncio.wait_for(session._turns(ws, 'listen'), 2)
        kinds = [event['type'] for event in sent]
        self.assertEqual(kinds.count('speech_text_buffer.commit'), 1)
        self.assertEqual(kinds.count('input_audio_buffer.append'), 2)
        self.assertNotIn('input_audio_buffer.commit', kinds)
        self.assertEqual(session.speaker.feed.call_count, 3)
        self.assertEqual(session.speaker.finish.call_count, 3)
        self.assertTrue(session.microphone_suspended.is_set())

    async def test_only_double_wake_cancels_playback_and_opens_uplink(self):
        session = DemoSession.__new__(DemoSession)
        session.narration = '大家好，我是小波。'
        session.opening_requested = False
        session.stopping = threading.Event()
        session.microphone_suspended = threading.Event()
        session.input_queue = queue.Queue()
        session.stats = {'uploaded_bytes': 0}
        session.audio_mode = 'off'
        session._set_audio_mode = lambda mode: setattr(session, 'audio_mode', mode)
        session._record_frontend = Mock()
        session.report = Mock()
        session.speaker = Mock()
        session.frontend = Mock()
        session.frontend.current.return_value = True
        events = asyncio.Queue()
        sent = []

        session.speaker.pending_response_ids.return_value = ()
        session.speaker.is_playing.side_effect = lambda: not session.speaker.interrupt.called
        session.speaker.processing_token.side_effect = (
            lambda: None if session.speaker.interrupt.called else (0, 'opening'))
        session._detect_wake = Mock(side_effect=[False, True])

        async def send(message):
            kind = json.loads(message)['type']
            sent.append(kind)
            if kind == 'speech_text_buffer.commit':
                events.put_nowait(json.dumps(dict(type='response.created', response_id='opening')))
            if kind == 'input_audio_unmute.commit':
                session.input_queue.put_nowait(bytes(640))
            if kind == 'input_audio_buffer.append':
                session.stopping.set()

        ws = Mock(send=send, recv=events.get)
        task = asyncio.create_task(session._turns(ws, 'listen'))
        try:
            while session.audio_mode != 'duplex' and not task.done():
                await asyncio.sleep(.001)
            session.input_queue.put_nowait(b'single')
            session.input_queue.put_nowait(b'double')
            await asyncio.wait_for(task, 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(sent, ['speech_text_buffer.commit', 'response.cancel',
                                'input_audio_unmute.commit', 'input_audio_buffer.append'])
        session.speaker.interrupt.assert_called_once_with('double_wake')
        self.assertEqual(session._detect_wake.call_count, 2)
        self.assertEqual(session.stats['uploaded_bytes'], 640)
        self.assertTrue(session.microphone_suspended.is_set())
