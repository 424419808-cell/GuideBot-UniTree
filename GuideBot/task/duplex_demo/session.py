"""Task 4 streams microphone audio over one automatic-turn Qwen connection."""
import asyncio
import base64
import queue
import time

from GuideBot.conversation.m260c import M260CSession
from GuideBot.conversation.providers.qwen.session import QwenM260CSession


class DemoSession(QwenM260CSession):
    def __init__(self, *args, narration, **kwargs):
        super().__init__(*args, **kwargs)
        self.narration = narration
        self.opening_requested = False

    def _initial_dialog_state(self):
        return 'listen'

    def _recover_active_transport(self):
        return True

    async def _dialogue(self):
        await M260CSession._dialogue(self)

    async def _turns(self, ws, state):
        response_id = None
        awaiting_audio = False
        deadline = None
        listening = False
        first_upload = True
        receiver = asyncio.create_task(ws.recv())
        try:
            if not self.opening_requested:
                await self._send_event(ws, 'speech_text_buffer.commit', text=self.narration)
                self.opening_requested = True
                awaiting_audio = True
                deadline = time.monotonic() + 30
            while not self.stopping.is_set():
                if receiver.done():
                    event = self._decode(receiver.result())
                    receiver = asyncio.create_task(ws.recv())
                    kind = event['type']
                    rid = event.get('response_id')
                    if kind == 'input_audio_buffer.committed':
                        awaiting_audio = True
                        deadline = time.monotonic() + 30
                    elif kind == 'response.created':
                        response_id = rid
                        awaiting_audio = True
                        deadline = time.monotonic() + 30
                    elif kind == 'response.output_audio.delta' and response_id and rid == response_id:
                        self.speaker.feed(rid, base64.b64decode(event['delta'], validate=True))
                        deadline = time.monotonic() + 30
                    elif kind == 'response.output_audio.done' and response_id and rid == response_id:
                        if event.get('status') == 'cancelled':
                            self.speaker.cancel(rid, 'cloud_cancelled')
                        else:
                            self.speaker.finish(rid)
                        awaiting_audio = False
                        response_id = None
                        deadline = None
                    elif kind == 'response.output_text.done' and event.get('spoken'):
                        self._audio_trace('demo.transcript', response_id=rid, text=event['text'])
                if deadline is not None and time.monotonic() >= deadline:
                    raise asyncio.TimeoutError('Task 4 Qwen response timed out')
                should_listen = (not awaiting_audio and not self.speaker.pending_response_ids()
                                 and not self.speaker.is_playing())
                mode = 'listen' if should_listen else 'duplex'
                if mode != self.audio_mode:
                    self._set_audio_mode(mode)
                    self._discard_microphone()
                    self.microphone_suspended.clear()
                if should_listen != listening:
                    await self._send_event(ws, 'input_audio_unmute.commit' if should_listen
                                           else 'input_audio_mute.commit')
                    if should_listen:
                        self.report('demo.listening', '小波正在收听，请直接提问。')
                    listening = should_listen
                try:
                    pcm = self.input_queue.get_nowait()
                except queue.Empty:
                    pass
                else:
                    token = self.speaker.processing_token()
                    if not self.frontend.current(pcm, token):
                        continue
                    if listening:
                        await self._send_event(ws, 'input_audio_buffer.append',
                                               audio=base64.b64encode(pcm).decode('ascii'))
                        self.stats['uploaded_bytes'] += len(pcm)
                        self._record_frontend('microphone-uploaded', pcm)
                        if first_upload:
                            self.report('demo.first_uplink', '麦克风首帧已上传至 Qwen。')
                            first_upload = False
                    elif token is not None and self._detect_wake(pcm):
                        self.speaker.interrupt('double_wake')
                        if response_id is not None:
                            await self._send_event(ws, 'response.cancel')
                        self.report('demo.interrupted', '已识别“小波小波”。',
                                    response_id=response_id or token[1])
                        response_id = None
                        awaiting_audio = False
                        deadline = None
                    await asyncio.sleep(0)
                    continue
                await asyncio.wait({receiver}, timeout=.01)
        finally:
            self.microphone_suspended.set()
            self._set_audio_mode('off')
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
