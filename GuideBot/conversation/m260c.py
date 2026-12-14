"""SeedDuplex transport for the shared G1 audio and gesture pipeline."""
import asyncio
import base64
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import queue
import socket
import ssl
import threading
import time
import uuid
from urllib.parse import urlsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake

from GuideBot.conversation.knowledge import load_environment, read_conversation_prompt
from GuideBot.configuration import USER_CONFIG_DIRECTORY
from GuideBot.conversation.realtime import ServiceRealtimeSession

GREETING = '您好，请问有什么可以帮您？'
CONFIG = Path(__file__).resolve().parents[2] / 'GuideBot/conversation/config/frontend'


class ReopenAudioDialogue(Exception):
    """The provider can no longer safely associate incoming events with a new turn."""


class CloudResponseIdleTimeout(RuntimeError):
    """Provider closed an otherwise healthy session for lack of responses."""
    state = None



def audio_settings(*, wake_enabled=True):
    values = json.loads((CONFIG/'audio.json').read_text(encoding='utf-8'))
    if type(values.get('aec_threads')) is not int or not 1 <= values['aec_threads'] <= 32:
        raise ValueError('aec_threads must be an integer in 1..32')
    # Listening is always raw PCM, including when old config/env switches remain.
    values.update(listen_denoise=False, listen_agc=False)
    deps = Path.home()/'.local/share/guidebot/deps'
    values['asr_model'] = os.getenv('GUIDEBOT_DOUBAO_ASR_MODEL', str(deps/'SeACo'))
    values['denoise_model'] = os.getenv('GUIDEBOT_DOUBAO_DENOISE_MODEL', str(deps/'DPDFNet/dpdfnet2_48khz_hr.onnx'))
    if wake_enabled:
        labels = (CONFIG/'wake_words.txt').read_text(encoding='utf-8-sig').splitlines()
        values['wake_words'] = [line.strip() for line in labels if line.strip() and not line.lstrip().startswith('#')]
        if not values['wake_words'] or any('@' in word for word in values['wake_words']):
            raise ValueError('wake_words.txt must contain ASR text keywords, not KWS phonemes')
    values['serial'] = os.getenv('GUIDEBOT_M260C_SERIAL')
    values['data_serial'] = os.getenv('GUIDEBOT_M260C_DATA_SERIAL')
    models = [Path(values['denoise_model'])]
    if wake_enabled:
        models.insert(0, Path(values['asr_model'])/'model.pt')
    for path in models:
        if not path.is_file():
            raise ValueError('Voice frontend resource missing: ' + str(path))
    return values


class WakeWord:
    """SeACo and Silero evaluate the same fixed wake window in parallel."""
    def __init__(self, options, model=None):
        from GuideBot.conversation.processing.wake import ASRWakeDetector
        self.detector = ASRWakeDetector(
            Path(options['asr_model']), keywords=options.get('wake_words', ['小创']), model=model,
            hotwords=options.get('wake_hotwords'), max_keyword_gap_ms=options.get('wake_max_keyword_gap_ms'),
        )

    def reset(self):
        self.detector.reset()

    def discontinuity(self, missing_samples):
        self.detector.discontinuity(missing_samples)

    def detect(self, pcm):
        import numpy as np
        return self.detector.detect(np.frombuffer(pcm, '<i2'))

    def input_position(self):
        return self.detector.pending_start + len(self.detector.pending)

    def quiesce(self):
        self.detector.reset()
        self.detector.pool.submit(lambda:None).result(timeout=30)

    def close(self):
        self.detector.close()


class M260CSession(ServiceRealtimeSession):
    input_rate = 16000
    voice_interrupt_enabled = False
    diagnostic_tracks = ('microphone-denoise', 'microphone-aec', 'microphone-agc',
                         'aec-reference', 'wake-input', 'microphone-uploaded')
    connect_attempts = 3
    handshake_timeout_s = 12
    dialog_timeout_s = 8
    # 3*(12s handshake + 8s session) + 1s/2s backoff, plus audio startup.
    startup_timeout_s = 75
    tcp_maxseg = 1200

    def __init__(self, *args, provider_options, force_submit=False, wake_enabled=True, **kwargs):
        self.provider_options = provider_options
        self.force_submit = force_submit
        self.duplex_aec = provider_options.get('duplex_aec', False)
        self.endpoint = None
        if force_submit:
            from GuideBot.conversation.processing.endpoint import SpeechEndpoint
            self.endpoint = SpeechEndpoint(**provider_options.get('endpoint_options', {}))
        kwargs.pop('voice_interrupt_enabled', None)
        # Do not construct the inherited all-time StepFun AEC/AGC chain.
        kwargs.update(aec=False, agc=False, mic_gate_dbfs=None)
        self.frontend = None
        self.resident_audio=provider_options.get('_resident_audio')
        self.capture_paused=threading.Event()
        self.audio_mode = 'off'
        self.audio_options = provider_options.get('audio') or audio_settings()
        if getattr(self, 'interrupt_wake_words', None):
            self.audio_options = dict(self.audio_options, wake_words=list(self.interrupt_wake_words))
        # Torch must load before the other native frontend libraries on Jetson.
        self.wake = None
        if wake_enabled:
            self.wake = (self.resident_audio.wake(self.audio_options) if self.resident_audio is not None
                         else WakeWord(self.audio_options))
        try:
            super().__init__(*args, **kwargs)
        except BaseException:
            if self.wake is not None:
                self.wake.close()
            raise
        self.provider_options = provider_options
        if self.resident_audio is not None:self.speaker.client_factory=self.resident_audio.speaker_client
        self.speaker.on_reference = self._speaker_reference
        if self.duplex_aec:
            self.speaker.processing_tail_s = .2
        if self.gesture_enabled:
            self.speaker.initial_delay_s = provider_options['lead_ms']/1000
        self.dialog_id = None
        self.microphone_suspended = threading.Event()
        self.terminal_wake = threading.Event()
        self.listen_ready = threading.Event()
        self.capture_ready = threading.Event()
        self.capture_last_received = None
        self.capture_probe_started = None
        self.loop = self.transport_task = None
        from GuideBot.conversation.speech_marks import SpeechMarks
        self.speech_marks = SpeechMarks(self._speech_mark_event)

    def _speech_mark_event(self, kind, **fields):
        for key in ('marked_at', 'start_at'):
            if key in fields:
                fields[key.replace('_at', '_elapsed')] = fields.pop(key)-self.started_at
        with self.log_lock:
            self._write_log('speech_marker.'+kind, **fields)

    def mark_speech(self, pressed_at=None):
        if self.stopping.is_set():
            return dict(handled=False, status='inactive')
        mark = (self.speech_marks.start if getattr(self, 'mark_question_start_only', False)
                else self.speech_marks.toggle)
        return mark(self.audio_mode == 'listen', pressed_at)

    def _finish_speech_marks(self, reason):
        marks = getattr(self, 'speech_marks', None)
        if marks is not None:
            marks.finish(reason)

    def _request_initial_base_pose(self):
        if not (not self.idle_after_reply and self.gesture_enabled and self.provider_options['greeting']):
            super()._request_initial_base_pose()

    def _prepare_greeting_gesture(self, rid):
        if not self.gesture_enabled or self.gestures is None:
            return
        from GuideBot.actions.catalog import units_for

        units = units_for(GREETING)
        cue = next(i for i, unit in enumerate(units) if unit['text_offset'] == GREETING.index('请'))
        # Approximate cue time in the fixed greeting, relative to playback.
        anchors = [dict(index=i, **{key: unit[key] for key in ('text', 'text_offset')},
                        start=max(0., 1.1 + (i - cue) * .08)) for i, unit in enumerate(units)]
        plan = dict(action='B_Open_Hold', keyframes=[dict(frame=0, unit=cue)], hold_s=.3)
        self.gestures.submit('prepared', rid, text=json.dumps(dict(
            text=GREETING, anchors=anchors, plans=[plan]), ensure_ascii=False))

    def _start_transport(self):
        self.thread = threading.Thread(target=self._run_doubao, name='doubao-realtime', daemon=True)
        self.thread.start()

    def _run_doubao(self):
        try:
            asyncio.run(self._dialogue())
        except asyncio.CancelledError:
            pass
        except Exception as error:
            if not self.stopping.is_set():
                self.fail(error)

    def _close_socket(self):
        if self.loop is not None and not self.loop.is_closed():
            # fail() can run on either the audio capture thread or the transport thread.
            self.loop.call_soon_threadsafe(self.transport_task.cancel)



    def _ready_message(self):
        if self.idle_after_reply:
            return '豆包已就绪，导览播放中可说“小创”或按回车打断提问。'
        return '豆包已就绪，请说“小创”唤醒；普通对话不打断；聆听时空回车标记发言起止，stop停止会话。'

    def _initial_dialog_state(self):
        return 'wake'

    def _task_wake(self, state):
        callback = getattr(self, 'task_wake_callback', None)
        if callback is None:
            return False
        callback(state)
        self.stopping.set()
        return True

    def _wake_allowed(self):
        return True

    def _set_audio_mode(self, mode):
        if getattr(self, 'detect_listen_wake', False) and getattr(self, 'audio_mode', None) == 'listen' and mode != 'listen':
            self.listen_gap_started = time.monotonic()
        self.audio_mode = mode
        frontend = getattr(self, 'frontend', None)
        if frontend is not None:
            frontend.set_mode(mode)

    def _audio_trace(self, event, at=None, **details):
        with self.log_lock:
            self._write_log(event, observed_at=at, **details)

    def _record_frontend(self, track, pcm):
        if self.audio_diagnostic is not None:
            self.audio_diagnostic.write(track, pcm, time.monotonic(), mode=self.audio_mode)

    def _start_audio(self, upload=None):
        from GuideBot.conversation.processing.frontend import Frontend
        if self.frontend is None:
            if self.wake is not None:
                self.wake.detector.trace = self._audio_trace
            extra=self.resident_audio.frontend(self.audio_options,self.idle_after_reply) if self.resident_audio is not None else {}
            self.frontend = Frontend(self.audio_options, tour=self.idle_after_reply,
                                     duplex_aec=getattr(self, 'duplex_aec', False),
                                     wake=self.wake, trace=self._audio_trace,
                                     record=self._record_frontend,**extra)
            if self.frontend.echo is not None:self.frontend.echo.on_event=self._audio_trace
            self.frontend.set_mode(self.audio_mode)
            self.stats['frontend_options'] = {k: self.audio_options[k]
                                             for k in ('listen_denoise', 'listen_agc', 'aec_threads')}
            self.report('frontend.ready', 'M260C语音前端就绪；聆听'+('DPDFNet降噪' if self.audio_options['listen_denoise'] else '不降噪')+' → '+('AGC开启' if self.audio_options['listen_agc'] else 'AGC关闭')+'。',
                        options=self.stats['frontend_options'])
            if self.idle_after_reply:
                self.report('frontend.tour_wake', '导览打断：LocalVQE v1.4（200K、delay=0、无自动校准）→ SeACo（2秒窗/1秒步长）。',
                            adapter='PlaybackEcho', calibration_enabled=False, delay_ms=0,
                            keywords=self.audio_options['wake_words'], hotwords=self.audio_options.get('wake_hotwords'),
                            max_keyword_gap_ms=self.audio_options.get('wake_max_keyword_gap_ms'), window_s=2, hop_s=1)
        return super()._start_audio(upload)

    def _is_narration_audio(self, response_id):
        return self.idle_after_reply

    def _speaker_reference(self, pcm, started_at, **details):
        if self.frontend is not None and (getattr(self, 'duplex_aec', False)
                                         or self._is_narration_audio(details.get('response_id'))):
            self.frontend.add_reference(pcm, started_at, **details)
        return super()._speaker_reference(pcm, started_at, **details)

    def _playback_event(self, kind, **details):
        frontend = getattr(self, 'frontend', None)
        if (kind=='playback.started' and self._is_narration_audio(details.get('response_id'))
                and not getattr(self,'capture_paused',threading.Event()).is_set()):
            # Arrival dispatch changes the tour state before narration starts.
            # Restore wake detection here, after navigation's off mode.
            self._set_audio_mode('tour_playback')
        if frontend is not None and (kind == 'playback.stopped' or
                (kind == 'playback.drained_estimated' and getattr(self, 'duplex_aec', False))):
            # Trim only after the SDK stop RPC actually completed, not when
            # the controller merely requested an interruption.
            stopped_at = time.monotonic()
            if kind == 'playback.drained_estimated':
                stopped_at += self.speaker.processing_tail_s
            frontend.stop_playback(stopped_at)
        return super()._playback_event(kind, **details)

    def _capture(self):
        from GuideBot.robot.audio.m260c.capture import microphone_packets
        from GuideBot.conversation.processing.capture_worker import CaptureWorker
        self.capture_expected_seq = 0
        self.capture_ready.clear()
        self.capture_last_received = self.capture_probe_started = None
        worker = CaptureWorker(self._process_capture_packet, self.fail, self.stats,trace=self._audio_trace)
        worker.start()
        try:
            session=self
            class CaptureStop:
                def is_set(self):return session.stopping.is_set() or session.capture_paused.is_set()
                def wait(self,timeout=None):
                    deadline=None if timeout is None else time.monotonic()+timeout
                    while not self.is_set():
                        remaining=.05 if deadline is None else min(.05,deadline-time.monotonic())
                        if remaining<=0:return False
                        session.capture_paused.wait(remaining)
                    return True
            for seq, block, received_at in microphone_packets(
                    CaptureStop(), self.stats, control=self.audio_options.get('serial'),
                    data=self.audio_options.get('data_serial'), trace=self._audio_trace):
                if (self.capture_last_received is None or received_at-self.capture_last_received > .5):
                    self.capture_probe_started = received_at
                    self.capture_ready.clear()
                self.capture_last_received = received_at
                if received_at-self.capture_probe_started >= .2:
                    self.capture_ready.set()
                context = (self.frontend.snapshot(), self.speaker.processing_token())
                if not worker.offer(seq, block, received_at, context):
                    break
        except Exception as error:
            if not self.stopping.is_set():
                self.fail(error)
        finally:
            worker.close()

    def _capture_is_ready(self):
        at = self.capture_last_received
        return bool(self.capture_ready.is_set() and at is not None and
                    0 <= time.monotonic()-at <= .5 and not self.stopping.is_set())

    def _wait_capture_ready(self, timeout=12):
        deadline = time.monotonic()+timeout
        while not self.stopping.is_set():
            if self._capture_is_ready():
                self.report('startup.capture_verified', '已连续收到M260C原始音频，采音检查通过。')
                return True
            if time.monotonic() >= deadline:
                self.fail(RuntimeError('M260C初始化检查失败：未收到持续的新鲜原始音频。'))
                return False
            self.stopping.wait(.02)
        return False

    async def _wait_startup_confirmation(self, ws):
        gate = getattr(self, 'startup_gate', None)
        if gate is None or gate.released.is_set():
            return
        self._set_audio_mode('off')
        self.microphone_suspended.set()
        message = self._ready_message()
        for provider in ('豆包', 'Qwen', 'StepFun'):
            message = message.replace(provider+'已就绪', '已就绪')
        message = message.replace('小创', ' / '.join(self.audio_options['wake_words']))
        receiver = asyncio.create_task(ws.recv()) if ws is not None else None
        def healthy():
            raw = getattr(ws, 'ws', ws)
            return (self._capture_is_ready() and (receiver is None or not receiver.done()) and
                    not getattr(raw, 'closed', False))
        gate.prepare(self, healthy, lambda: self.report('ready', message))
        try:
            while not gate.released.is_set():
                if self.stopping.is_set():raise InterruptedError('Stopped before final startup confirmation')
                if receiver is not None and receiver.done():
                    # Consume idle/close/error events even while the user is
                    # deciding; an expired cloud connection is never ready.
                    self._decode(receiver.result())
                    receiver = asyncio.create_task(ws.recv())
                await asyncio.sleep(.02)
        finally:
            gate.withdraw(self)
            if receiver is not None:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)

    def pause_for_navigation(self):
        self.microphone_suspended.set();self._set_audio_mode('off')
        self.capture_paused.set()
        for worker in self.workers:
            if worker.name=='g1-microphone':
                worker.join(timeout=25)
                if worker.is_alive():raise RuntimeError('采音尚未停止，拒绝同时启动导航')
        self.wake.quiesce();self._discard_microphone()
        if self.timestamps is not None and hasattr(self.timestamps,'pause'):self.timestamps.pause()
        self.report('frontend.navigation_paused','行走期间已停止采音与对齐任务，保留模型。')

    def resume_after_navigation(self):
        if self.stopping.is_set():return
        self._discard_microphone();self.frontend.reset_capture();self.wake.reset()
        if self.frontend.echo is not None:
            self.frontend.echo.reset_stage()
        if self.timestamps is not None and hasattr(self.timestamps,'resume'):self.timestamps.resume()
        self.capture_paused.clear()
        worker=threading.Thread(target=self._capture,name='g1-microphone',daemon=True)
        self.workers=[w for w in self.workers if w.is_alive()]+[worker]
        worker.start();self.microphone_suspended.clear()
        self.report('frontend.navigation_resumed','导航已停止，恢复采音；模型未重新加载。')

    def _process_capture_packet(self, seq, block, received_at, context=None):
        stage_started=time.monotonic()
        stages={}
        def measured(name):
            nonlocal stage_started
            now=time.monotonic();stages[name]=(now-stage_started)*1000;stage_started=now
        from GuideBot.robot.audio.m260c.capture import CAPTURE_FRAMES
        from GuideBot.robot.audio.m260c.array import mix_microphones
        from GuideBot.conversation.processing.frontend import SMALL_GAP_SAMPLES
        missing_samples = max(0, seq-self.capture_expected_seq) * CAPTURE_FRAMES
        if seq != self.capture_expected_seq:
            if seq < self.capture_expected_seq:
                self.frontend.reset_capture()
            policy = ('reset_clock' if seq < self.capture_expected_seq else
                      'silence' if missing_samples <= SMALL_GAP_SAMPLES else 'reset_window')
            self._audio_trace('capture.gap', expected_seq=self.capture_expected_seq, actual_seq=seq,
                              missing_samples=missing_samples, policy=policy)
        self.capture_expected_seq = seq + 1
        pcm = mix_microphones(block).tobytes()
        measured('mix')
        self.stats['microphone_packets'] += 1
        self.stats['nonzero_packets'] += int(any(pcm))
        if self.audio_diagnostic is not None:
            self.audio_diagnostic.write('microphone', pcm, received_at, seq=seq)
        measured('record_raw')
        token = self.speaker.processing_token()
        if context is not None and context != (self.frontend.snapshot(), token):
            self.stats['capture_stale_packets'] = self.stats.get('capture_stale_packets', 0)+1
            return
        narration_token = token if token and (getattr(self, 'duplex_aec', False)
                                            or self._is_narration_audio(token[1])) else None
        frames = self.frontend.process(pcm, received_at, narration_token, gap_samples=missing_samples)
        measured('frontend')
        for frame in frames:
            if context is not None and context != (self.frontend.snapshot(), self.speaker.processing_token()):
                # Reject frames whose mode or playback changed during processing.
                continue
            if not self.frontend.current(frame, self.speaker.processing_token()):
                continue
            frame.capture_seq = seq
            frame.capture_received_at = received_at
            self._queue_microphone(frame)
        measured('enqueue')
        self.stats['dsp_stages_ms']=stages

    def _detect_wake(self, pcm):
        frontend = getattr(self, 'frontend', None)
        if frontend is not None:
            return frontend.detect(pcm, self.speaker.processing_token())
        return self.wake.detect(pcm)  # Transport-only adapters used in protocol tests.

    def stop(self):
        self.stopping.set()
        self._finish_speech_marks('session_stopped')
        self._close_socket()
        # Serial shutdown can require a read timeout and the firmware's final
        # disable acknowledgement. Join capture before releasing native DSP.
        for worker in self.workers:
            if worker is not threading.current_thread():
                worker.join(timeout=12)
        try:
            result = super().stop()
        finally:
            frontend = getattr(self, 'frontend', None)
            if frontend is not None:
                frontend.close()
            elif self.wake is not None:
                self.wake.close()
        duplex = getattr(self, 'duplex_aec', False)
        result.update(model='seeduplex-1.2.6.1', cloud_rate=16000,
                      microphone_backend='m260c', frontend=(frontend.stats if frontend else None),
                      aec=self.idle_after_reply or duplex,
                      aec_scope='duplex' if duplex else 'tour_interrupt_playback_only',
                      aec_stats=frontend.stats.get('aec') if frontend else None,
                      agc2_enabled=self.audio_options.get("listen_agc", False),
                      agc2_stats=frontend.stats.get('agc') if frontend else None)
        return result

    async def _local_task_wake(self):
        self.loop = asyncio.get_running_loop()
        self.transport_task = asyncio.current_task()
        try:
            if not await self.loop.run_in_executor(None, self._start_audio):
                return
            await self._wait_startup_confirmation(None)
            if getattr(self, 'startup_gate', None) is None:
                self.report('ready', self._ready_message())
            self._set_audio_mode('wake')
            self.microphone_suspended.clear()
            while not self.stopping.is_set():
                try:
                    pcm = self.input_queue.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(.01)
                    continue
                if self._detect_wake(pcm):
                    self._task_wake('wake')
                    return
        finally:
            self.loop = self.transport_task = None

    async def _dialogue(self):
        self.loop = asyncio.get_running_loop()
        self.transport_task = asyncio.current_task()
        recovery_reason = None
        timeout_id = None
        initial_transport_pending = not self.ready.is_set()
        arrival_gate = getattr(self, 'arrival_audio_gate', None)
        try:
            next_state = self._initial_dialog_state()
            while not self.stopping.is_set():
                self.microphone_suspended.set()
                self._discard_microphone()
                try:
                    async with self._connected_dialog() as ws:
                        if arrival_gate is not None and not arrival_gate.is_set():
                            receiver = asyncio.create_task(ws.recv())
                            try:
                                while not arrival_gate.is_set() and not self.stopping.is_set():
                                    if receiver.done():
                                        self._decode(receiver.result())
                                        receiver = asyncio.create_task(ws.recv())
                                    await asyncio.sleep(.02)
                            finally:
                                receiver.cancel()
                                await asyncio.gather(receiver, return_exceptions=True)
                            if self.stopping.is_set():
                                return
                        if not self.ready.is_set():
                            started = time.monotonic()
                            if not await asyncio.get_running_loop().run_in_executor(None, self._start_audio):
                                return
                            self.report('startup.audio', '本地收音与播放初始化完成。',
                                        duration_s=time.monotonic()-started)
                            if next_state != 'listen' and getattr(self, 'startup_gate', None) is None:
                                self.report('ready', self._ready_message())
                        await self._wait_startup_confirmation(ws)
                        if initial_transport_pending:
                            await self._transport_ready()
                            initial_transport_pending = False
                        if timeout_id is not None:
                            self.report('qwen.timeout_reconnected', '超时后的新问答连接已就绪。',
                                        timeout_id=timeout_id, **ws.timeout_diagnostics())
                            timeout_id = None
                        if recovery_reason:
                            await self._play_retry_prompt()
                            recovery_reason = None
                        if next_state != 'listen':
                            self.microphone_suspended.clear()
                        next_state = await self._turns(ws, next_state)
                        self.microphone_suspended.set()
                except ReopenAudioDialogue as error:
                    self.microphone_suspended.set()
                    recovery_reason = str(error)
                    timeout_id = getattr(error, 'timeout_id', None)
                    next_state = 'wake' if self.idle_after_reply else 'listen'
                    self.report('qwen.asr_reconnect', '重新建立问答连接。',
                                reason=str(error) or 'commit_unconfirmed', timeout_id=timeout_id)
                except CloudResponseIdleTimeout as error:
                    if arrival_gate is not None and not self.ready.is_set():
                        self.report('qwen.preconnect_retry', '预连接空闲超时，正在重建。')
                        continue
                    gate = getattr(self, 'startup_gate', None)
                    if gate is not None and not gate.released.is_set() and self.ready.is_set():
                        next_state = self._initial_dialog_state()
                        self.report('startup.cloud_reconnect', '等待最终确认期间云端会话过期，正在恢复连接。')
                        continue
                    if (not self.idle_after_reply or not self.ready.is_set()
                            or error.state != 'wake' or self.active):
                        raise
                    # Narration/navigation are local. Recreate only the cloud
                    # session; do not cancel playback, actions or resume plans.
                    self.microphone_suspended.set()
                    next_state = 'wake'
                    self.report('qwen.idle_reconnect',
                                'Qwen回复空闲超时，重建云端会话；本地讲稿和动作继续。')
                except (asyncio.TimeoutError, OSError, ConnectionClosed, InvalidHandshake):
                    gate = getattr(self, 'startup_gate', None)
                    if gate is not None and not gate.released.is_set() and self.ready.is_set():
                        next_state = self._initial_dialog_state()
                        self.report('startup.cloud_reconnect', '初始化云端连接中断，恢复连接后才能最终确认。')
                        await asyncio.sleep(.2)
                        continue
                    if not (self.idle_after_reply or self._recover_active_transport()) or not self.ready.is_set():
                        raise
                    self.microphone_suspended.set()
                    self.report('doubao.reconnect', '豆包连接暂不可用，恢复导览并重试。')
                    self.speaker.interrupt(reason='doubao_disconnected')
                    for rid in tuple(self.active):
                        self.on_event(dict(type='response.done', response={'id': rid, 'status': 'cancelled'}))
                    await self._finish_question()
                    next_state = 'wake' if self.idle_after_reply else 'listen'
                    await asyncio.sleep(1)
        finally:
            self.loop = self.transport_task = None

    def _recover_active_transport(self):
        return False

    async def _before_next_listen(self, ws, receiver):
        return False

    async def _transport_ready(self):
        pass

    async def _play_retry_prompt(self):
        pass

    def _dialog_instructions(self):
        return self.instructions

    @staticmethod
    async def _send_event(ws, kind, **fields):
        await ws.send(json.dumps(dict(type=kind, **fields), ensure_ascii=False))

    def _decode(self, message):
        event = json.loads(message)
        if event['type'] == 'error':
            detail = event.get('error') or event
            code = str(detail.get('code', detail.get('status_code', 'unknown')))
            description = str(detail.get('message') or detail.get('msg') or '')
            # Do not dump the event: it can include request/authentication data.
            for value in getattr(self, 'provider_options', {}).get('headers', {}).values():
                if value:
                    description = description.replace(str(value), '[redacted]')
            secret = getattr(self, 'secret', None)
            if secret:
                description = description.replace(secret, '[redacted]')
            description = ' '.join(description.split())[:1500]
            reason = 'SeedDuplex 服务错误 ' + code
            if description:
                reason += ': ' + description
            raise RuntimeError(reason)
        if event['type'] == 'session.closed':
            raise RuntimeError('SeedDuplex 会话已结束')
        return event

    def _dialog_tools(self):
        return []

    async def _handle_tool_calls(self, ws, items):
        return


    def _queue_microphone(self, pcm):
        if self.microphone_suspended.is_set():
            return
        try:
            super()._queue_microphone(pcm)
        except queue.Full:
            # The capture worker is the sole producer. The transport may
            # have already taken a frame by the time we make room.
            try:
                dropped = self.input_queue.get_nowait()
            except queue.Empty:
                dropped = None
            super()._queue_microphone(pcm)
            if dropped is not None:
                count = self.stats.get('microphone_queue_dropped_frames', 0) + 1
                self.stats['microphone_queue_dropped_frames'] = count
                self._audio_trace('capture.uplink_queue_drop', dropped_frames=count,
                                  capture_seq=getattr(dropped, 'capture_seq', None),
                                  samples=len(dropped) // 2, mode=self.audio_mode)

    def _discard_microphone(self):
        while True:
            try:
                self.input_queue.get_nowait()
            except queue.Empty:
                return

    async def _wait_for_listening_gate(self):
        gate = getattr(self, 'listening_gate', None)
        while gate is not None and not gate.is_set():
            if self.stopping.is_set():raise InterruptedError('Stopped before arrival announcement completed')
            await asyncio.sleep(.02)

    async def _listen(self, ws):
        endpoint = getattr(self, 'endpoint', None)
        if endpoint is not None:
            endpoint.reset()
        marks = getattr(self, 'speech_marks', None)
        if marks is not None:
            marks.new_listen()
        self._discard_microphone()
        self._set_audio_mode('listen')
        if getattr(self, 'detect_listen_wake', False) and getattr(self, 'task_wake_detector_started', False):
            gap = max(1025, round((time.monotonic()-getattr(self,'listen_gap_started',time.monotonic()))*16000))
            self.wake.discontinuity(gap)
        else:
            self.wake.reset()
        self.task_wake_detector_started = True
        await self._send_event(ws, 'input_audio_unmute.commit')
        suspended = getattr(self, 'microphone_suspended', None)
        if suspended is not None:
            suspended.clear()
        listen_ready = getattr(self, 'listen_ready', None)
        if listen_ready is not None and not listen_ready.is_set():
            if self._initial_dialog_state() == 'listen' and getattr(self, 'startup_gate', None) is None:
                self.report('ready', self._ready_message())
            listen_ready.set()
        hint = ('空回车标记提问开始。' if getattr(self, 'mark_question_start_only', False)
                else '空回车仅标记发言开始/结束。')
        self.report('doubao.listen', '正在听，请说问题。' + hint)
        if endpoint is not None:
            vad = getattr(self, 'provider_options', {}).get('endpoint_options', {})
            self.report('doubao.local_vad_ready', '本地VAD判停后显式提交；回车仅记日志。',
                        silence_ms=round(vad.get('silence_s', .5)*1000),
                        min_speech_ms=round(vad.get('min_speech_s', .25)*1000),
                        max_speech_s=vad.get('max_speech_s', 30),
                        response_create=bool(getattr(self, 'input_commit_events', False)))

    question_timeout_s = None
    idle_after_reply = False

    def request_wake(self):
        """Queue a terminal wake; transport owns cancellation and question setup."""
        if not self.idle_after_reply:
            raise ValueError('普通对话不支持打断；stop停止会话')
        if self.stopping.is_set() or not self.ready.is_set() or self.loop is None:
            raise ValueError('豆包尚未就绪，不能开始提问')
        self.terminal_wake.set()

    async def _wake_tour(self, ws, state, rid, source):
        self._set_audio_mode('off')
        self.microphone_suspended.set()
        if state != 'wake':
            self._interrupt(rid, source)
            await self._send_event(ws, 'response.cancel')
        await self._begin_question(source=source)

    async def _begin_question(self, source='wake_word'):
        if source=='terminal_command':self.report('doubao.terminal_interrupt','已收到终端 wake，正在准备收音。',source=source)

    def _resume_transition(self, reply_text):
        return None

    async def _play_resume_fallback(self, spoken_reply):
        pass

    async def _finish_question(self):
        self._finish_speech_marks('question_finished_without_reply')

    def _question_cancelled(self):
        return False

    def _make_wait_prompt(self):
        return None

    async def _turns(self, ws, state):
        wait_prompt = self._make_wait_prompt() if state == 'listen' else None
        rid = None
        heard_audio = heard_text = uploaded = False
        awaiting_reply = False
        greeting = transition = False
        completed_reply = False
        reply_parts = []
        spoken_replies = {}
        last_audio_id = None
        resume_at = None
        next_upload = 0.0
        deadline = None
        timeout_stage = None
        playback_start_deadline = None
        reply_timeouts = (getattr(self, 'provider_options', {}).get('consultant_timeouts', {})
                          if state == 'listen' and not self.idle_after_reply else {})
        self._discard_microphone()
        if state != 'listen':
            self._set_audio_mode('tour_playback' if self.idle_after_reply else 'wake')
        if state == 'listen':
            await self._wait_for_listening_gate()
            await self._listen(ws)
            if self.question_timeout_s is not None:
                deadline = self.loop.time() + self.question_timeout_s
        receiver = asyncio.create_task(ws.recv())
        try:
            while not self.stopping.is_set():
                if (getattr(self, 'detect_listen_wake', False) and (state in {'reply','drain'} or awaiting_reply)
                        and not getattr(self, 'task_wake_pending', False) and self.wake.detect(b'')):
                    self.task_wake_pending = True
                    self.report('task.wake_deferred', '聆听窗口已识别唤醒词，等待本轮播放结束后切换任务。')
                if (getattr(self, 'task_wake_pending', False) and state == 'listen'
                        and not self.speaker.pending_response_ids() and not self.speaker.is_playing()):
                    self._task_wake(state)
                    return 'wake'
                terminal_wake = getattr(self, 'terminal_wake', None)
                if terminal_wake is not None and terminal_wake.is_set():
                    terminal_wake.clear()
                    if getattr(self, 'recording_interrupt_only', False) and not self._wake_allowed():
                        self.report('tour.interrupt_ignored', '当前不在讲稿播放阶段，忽略过期打断。')
                        continue
                    if state == 'listen' and not awaiting_reply:
                        self.report('doubao.already_listening', '当前已在收听，请直接提问。')
                    else:
                        await self._wake_tour(ws,state,rid,'terminal_enter' if self.idle_after_reply else 'terminal_command')
                        return 'listen'
                if state != 'wake' and self._question_cancelled():
                    self._interrupt(rid, 'tour_control')
                    await self._send_event(ws, 'response.cancel')
                    return 'wake'
                if receiver.done():
                    try:
                        event = self._decode(receiver.result())
                    except CloudResponseIdleTimeout as error:
                        error.state = state
                        raise
                    receiver = asyncio.create_task(ws.recv())
                    kind = event['type']
                    if wait_prompt is not None:
                        wait_prompt.observe(event, self.loop.time())
                    if kind == 'response.function_call_arguments.done' and state in {'listen', 'reply'}:
                        await self._handle_tool_calls(ws, event.get('items', []))
                        if event.get('pending_search'):
                            timeout_stage = 'search'
                            deadline = self.loop.time() + reply_timeouts.get('search_s', 60)
                    if state == 'listen' and kind in {
                            'conversation.item.input_audio_transcription.started',
                            'conversation.item.input_audio_transcription.delta'}:
                        if self.idle_after_reply:
                            deadline = self.loop.time() + 30
                    if (reply_timeouts and state == 'listen' and not awaiting_reply
                            and kind == 'input_audio_buffer.speech_stopped'
                            and event.get('reason') != 'turn_invalid'):
                        timeout_stage = 'commit'
                        deadline = self.loop.time() + reply_timeouts['commit_s']
                    if (state == 'listen' and kind == 'input_audio_buffer.committed'
                            and getattr(self, 'input_commit_events', False)):
                        item = event.get('item_id')
                        if item and item not in self.user_turns:
                            self.current_turn += 1
                            self.user_turns[item] = self.current_turn
                            self.committed_turn = self.current_turn
                            awaiting_reply = True
                            self._set_audio_mode('off')
                            if not getattr(self, 'answer_after_final_asr', False):
                                timeout_stage = 'response_start'
                                timeout_key = 'first_response_s' if self.current_turn == 1 else 'later_response_s'
                                deadline = self.loop.time() + reply_timeouts.get(timeout_key, 12)
                        self.on_event(event)
                    elif state == 'listen' and kind == 'qwen.invalid_turn_recovery_started':
                        awaiting_reply = True
                        self._set_audio_mode('off')
                        timeout_stage = 'response_start'
                        deadline = self.loop.time() + reply_timeouts.get('later_response_s', 12)
                    elif state == 'listen' and kind == 'qwen.final_asr_retry_started':
                        deadline = self.loop.time() + 25
                    elif (kind == 'conversation.item.input_audio_transcription.completed'
                          and event.get('item_id') in self.user_turns):
                        # StepFun may deliver final ASR after response audio. Log
                        # it without closing a newer listen period or counting twice.
                        if state == 'listen' and awaiting_reply:
                            if getattr(self, 'answer_after_final_asr', False):
                                deadline = self.loop.time() + 25
                            marks = getattr(self, 'speech_marks', None)
                            if marks is not None:
                                marks.transcript(event.get('transcript') or event.get('text', ''),
                                                 self.user_turns[event['item_id']])
                        self.on_event(event)
                    elif (state == 'listen' and kind == 'conversation.item.input_audio_transcription.completed'
                          and not getattr(self, 'final_asr_is_endpoint', True)):
                        # Final ASR and semantic endpoint arrive independently in Qwen.
                        self.on_event(event)
                        marks = getattr(self, 'speech_marks', None)
                        if marks is not None:
                            marks.transcript(event.get('transcript') or event.get('text', ''), self.current_turn + 1)
                    elif (state == 'listen' and kind == 'response.created'
                          and not getattr(self, 'final_asr_is_endpoint', True)):
                        awaiting_reply = True
                        self._set_audio_mode('off')
                        if timeout_stage != 'search':
                            timeout_stage = 'response_content'
                            deadline = self.loop.time() + reply_timeouts.get('content_s', 25)
                    elif state == 'listen' and kind == 'conversation.item.input_audio_transcription.completed':
                        transcript = (event.get('transcript') or event.get('text') or '').strip()
                        if not transcript:
                            self.report('doubao.asr_empty', '豆包返回空识别，重新开放收听。', response_id=rid)
                            await self._finish_question()
                            return 'wake' if self.idle_after_reply else 'listen'
                        awaiting_reply = True
                        self._set_audio_mode('off')
                        self.current_turn += 1
                        marks = getattr(self, 'speech_marks', None)
                        if marks is not None:
                            marks.transcript(transcript, self.current_turn)
                        self.committed_turn = self.current_turn
                        if rid is not None:
                            self.response_turns[rid] = self.current_turn
                        item = event.get('item_id') or f'doubao-{self.current_turn}'
                        self.user_turns[item] = self.current_turn
                        self.on_event(dict(type=kind, transcript=transcript, item_id=item))
                        deadline = self.loop.time() + 12
                    elif state == 'listen' and kind == 'conversation.item.input_audio_transcription.failed':
                        await self._finish_question()
                        if reply_timeouts and awaiting_reply:
                            raise ReopenAudioDialogue('asr_failed')
                        return 'wake' if self.idle_after_reply else 'listen'
                    elif kind in {'response.output_audio.delta', 'response.output_text.done', 'response.output_text.delta'}:
                        if state in {'listen', 'reply'}:
                            if rid is None:
                                await self._send_event(ws, 'input_audio_mute.commit')
                                state = 'reply'
                                self._set_audio_mode('off')
                                rid = event.get('response_id') or uuid.uuid4().hex
                                self.on_event(dict(type='response.created', response={'id': rid}))
                            marks = getattr(self, 'speech_marks', None)
                            if marks is not None and not (greeting or transition) and (
                                    event.get('delta') or event.get('text')):
                                marks.reply(rid)
                            if kind == 'response.output_audio.delta' and event.get('delta'):
                                if self.idle_after_reply:
                                    last_audio_id = event.get('response_id') or rid
                                if not heard_audio:
                                    if reply_timeouts:
                                        playback_start_deadline = self.loop.time() + 25
                                    self.report('doubao.first_audio', '收到豆包首包音频。', response_id=rid,
                                                source='transition' if transition else 'greeting' if greeting else 'answer')
                                heard_audio = True
                                self.on_event(dict(type='response.audio.delta', response_id=rid, delta=event['delta']))
                            elif not (greeting or transition) and kind == 'response.output_text.done' and event.get('text'):
                                reply_parts[:] = [event['text']]
                                self.on_event(dict(type='response.audio_transcript.done', response_id=rid,
                                                   transcript=event['text']))
                            elif not (greeting or transition) and kind == 'response.output_text.delta' and event.get('delta'):
                                reply_parts.append(event['delta'])
                                self.on_event(dict(type='response.audio_transcript.delta', response_id=rid,
                                                   delta=event['delta']))
                            if self.idle_after_reply and event.get('spoken'):
                                spoken_id = event.get('response_id') or rid
                                if kind == 'response.output_text.done' and event.get('text'):
                                    spoken_replies[spoken_id] = event['text']
                                elif kind == 'response.output_text.delta':
                                    spoken_replies[spoken_id] = (spoken_replies.get(spoken_id, '')
                                                                 + event.get('delta', ''))
                            if not heard_text and kind.startswith('response.output_text.') and (
                                    event.get('text') or event.get('delta')):
                                heard_text = True
                                self.report('doubao.first_text', '收到豆包首段回复文本。', response_id=rid)
                            timeout_stage = 'response_audio' if not heard_audio else 'response_stream'
                            deadline = self.loop.time() + reply_timeouts.get('content_s', 25)
                    elif kind == 'response.output_audio.done' and rid is not None and (heard_audio or heard_text):
                        if not heard_text:
                            self.report('doubao.no_reply_text', '本轮播报结束时未收到回复文本。', response_id=rid,
                                        source='transition' if transition else 'greeting' if greeting else 'answer')
                        self.on_event(dict(type='response.done', response={'id': rid,
                                           'status': event.get('status', 'completed')}))
                        completed_reply = event.get('status', 'completed') == 'completed' and not greeting
                        state, deadline = 'drain', None
                        if reply_timeouts and not heard_audio:
                            self.report('doubao.no_reply_audio', '未收到回复音频，请再说一遍。')
                            await self._finish_question()
                            raise ReopenAudioDialogue('no_reply_audio')
                        if reply_timeouts:
                            timeout_stage = 'playback'
                            # Playback may include a full cloud burst already queued locally.
                            deadline = self.loop.time() + 305
                    elif (kind in {'response.output_audio.done', 'response.done'}
                          and state == 'listen' and awaiting_reply
                          and (getattr(self, 'force_submit', False) or reply_timeouts)):
                        self.report('doubao.no_reply', '云端结束本轮但未返回可见回复，重新开放收听。')
                        if self.idle_after_reply:
                            await self._play_resume_fallback('')
                        await self._finish_question()
                        if reply_timeouts:
                            raise ReopenAudioDialogue('no_reply')
                        return 'wake' if self.idle_after_reply else 'listen'

                if wait_prompt is not None and state in {'listen', 'reply'}:
                    wait_prompt.tick(self.loop.time())
                if playback_start_deadline is not None:
                    if rid in getattr(self, 'playback_starts', {}):
                        playback_start_deadline = None
                    elif self.loop.time() >= playback_start_deadline:
                        timeout_stage, deadline = 'playback_start', playback_start_deadline
                if (state == 'drain' and playback_start_deadline is None
                        and not self.speaker.pending_response_ids() and not self.speaker.is_playing()):
                    if getattr(self, 'task_wake_pending', False):
                        self._task_wake('listen')
                        return 'wake'
                    rid = None
                    heard_audio = heard_text = uploaded = greeting = False
                    if self.idle_after_reply:
                        bridge = None if transition else self._resume_transition(''.join(reply_parts))
                        if bridge:
                            state, transition = 'reply', True
                            rid = uuid.uuid4().hex
                            heard_text = True
                            deadline = self.loop.time() + 8
                            self.on_event(dict(type='response.created', response={'id': rid}))
                            self.report('doubao.resume_transition', bridge, response_id=rid)
                            await self._send_event(ws, 'speech_text_buffer.commit', text=bridge)
                            continue
                        spoken = spoken_replies.get(last_audio_id, '') if completed_reply else ''
                        await self._play_resume_fallback(spoken)
                        spoken_replies.clear()
                        last_audio_id = None
                        state = 'narration_pause'
                        resume_at = self.loop.time() + getattr(self, 'resume_pause_s', 1.0)
                    else:
                        reply_parts.clear()
                        awaiting_reply = False
                        deadline = timeout_stage = None
                        next_upload = 0.0
                        if completed_reply and await self._before_next_listen(ws, receiver):
                            receiver = asyncio.create_task(ws.recv())
                        state = 'listen'
                        await self._listen(ws)
                if state == 'narration_pause' and self.loop.time() >= resume_at:
                    await self._finish_question()
                    if getattr(self, 'background_qwen', False):
                        return 'wake'
                    state, transition = 'wake', False
                    self._set_audio_mode('tour_playback')
                    reply_parts.clear()
                    self.wake.reset()
                    self._discard_microphone()
                if deadline is not None and self.loop.time() >= deadline:
                    if getattr(self, 'answer_after_final_asr', False) and ws.pending_asr:
                        await ws.retry_final_asr('timeout' if ws.asr_item else 'commit_unconfirmed')
                        deadline = self.loop.time() + 25
                        continue
                    if reply_timeouts and timeout_stage:
                        error = ReopenAudioDialogue(timeout_stage)
                        diagnostics = getattr(ws, 'timeout_diagnostics', None)
                        details = {}
                        if callable(diagnostics):
                            error.timeout_id = uuid.uuid4().hex
                            details = dict(timeout_id=error.timeout_id, **diagnostics())
                        self.report('doubao.turn_timeout', '本轮处理超时，请在恢复收听后再说一遍。',
                                    phase=timeout_stage, response_id=rid, **details)
                        if rid is not None:
                            self._interrupt(rid, 'qwen_'+timeout_stage+'_timeout')
                        await self._finish_question()
                        raise error
                    if self.idle_after_reply and state == 'listen':
                        self.report('doubao.question_timeout', '未识别到问题，恢复导览。')
                    self._interrupt(rid, 'doubao_reply_timeout')
                    if self.idle_after_reply and (awaiting_reply or state == 'reply'):
                        await self._play_resume_fallback('')
                    await self._finish_question()
                    return 'wake' if self.idle_after_reply else 'listen'

                if state == 'listen' and self.loop.time() < next_upload:
                    await asyncio.sleep(min(.01, next_upload - self.loop.time()))
                    continue
                try:
                    pcm = self.input_queue.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(.01)
                    continue
                frontend = getattr(self, 'frontend', None)
                if frontend is not None and not frontend.current(pcm, self.speaker.processing_token()):
                    continue
                if state == 'listen' and not awaiting_reply:
                    if getattr(self, 'detect_listen_wake', False) and getattr(pcm, 'gap_samples', 0):
                        self.wake.discontinuity(pcm.gap_samples)
                        continue
                    if (getattr(self, 'detect_listen_wake', False) and self.wake.detect(getattr(pcm, 'wake_pcm', pcm))
                            and self._task_wake(state)):
                        return 'wake'
                    await self._send_event(ws, 'input_audio_buffer.append', audio=base64.b64encode(pcm).decode('ascii'))
                    if wait_prompt is not None:
                        wait_prompt.accept_audio(pcm, self.loop.time())
                    self.stats['uploaded_bytes'] += len(pcm)
                    if getattr(self, 'audio_diagnostic', None) is not None:
                        self.audio_diagnostic.write('microphone-uploaded', pcm, time.monotonic(),
                            capture_seq=getattr(pcm, 'capture_seq', None),
                            capture_received_at=getattr(pcm, 'capture_received_at', None),
                            frontend_epoch=getattr(pcm, 'epoch', None))
                    # Keep the nominal 20 ms cadence. When DSP delivers a
                    # batch late, briefly catch up to the live capture clock.
                    if getattr(pcm, 'capture_received_at', None) is not None and self.input_queue.qsize() >= 5:
                        next_upload = self.loop.time() + .01
                    else:
                        next_upload = max(next_upload + .02, self.loop.time() + .01)
                    if not uploaded:
                        uploaded = True
                        self.report('doubao.first_uplink', '已发送本轮首帧麦克风音频。',
                                    turn=self.current_turn + 1)
                    endpoint = getattr(self, 'endpoint', None)
                    if endpoint is not None:
                        was_started = endpoint.started
                        ended = endpoint.accept(pcm)
                        if endpoint.started and not was_started:
                            self.report('doubao.local_vad_start', '本地VAD检测到人声。',
                                        input_samples=endpoint.samples)
                        if ended:
                            # The triggering frame (including silence tail) has
                            # already been sent. Queue backlog is never a clock:
                            # decide only on the same ordered PCM sent upstream.
                            awaiting_reply = True
                            self._set_audio_mode('off')
                            gating = getattr(self, 'answer_after_final_asr', False)
                            if gating:
                                segment = endpoint.vad.front
                                speech_end_sample = segment.start + len(segment.samples)
                                trailing_s = max(0, endpoint.samples - speech_end_sample) / 16000
                                self._audio_trace('qwen.local_speech_end',
                                                  at=time.monotonic() - trailing_s,
                                                  turn=self.current_turn + 1,
                                                  trailing_audio_s=trailing_s)
                            await self._send_event(ws, 'input_audio_buffer.commit')
                            await self._send_event(ws, 'input_audio_mute.commit')
                            timeout = self.provider_options.get('final_asr_timeout_s', 5) if gating else 12
                            timeout_stage = 'commit'
                            deadline = self.loop.time() + timeout
                            self.report('doubao.explicit_submit', '本地VAD判停，已显式提交输入。',
                                        input_samples=endpoint.samples,
                                        response_create=bool(getattr(self, 'input_commit_events', False)) and not gating)
                elif (state == 'wake' or (self.idle_after_reply and self.voice_interrupt_enabled
                                          and state in {'reply', 'drain'})) and self._wake_allowed() and self._detect_wake(pcm):
                    if self._task_wake(state):
                        return 'wake'
                    if self.idle_after_reply:
                        await self._wake_tour(ws, state, rid, 'wake_word')
                        return 'listen'
                    if state == 'wake':
                        if self.provider_options['greeting']:
                            state, greeting = 'reply', True
                            self._set_audio_mode('off')
                            deadline = self.loop.time() + 12
                            rid = uuid.uuid4().hex
                            self.on_event(dict(type='response.created', response={'id': rid}))
                            self._prepare_greeting_gesture(rid)
                            heard_text = True
                            self.report('doubao.greeting', '唤醒成功，发送豆包固定问候。', response_id=rid)
                            await self._send_event(ws, 'speech_text_buffer.commit', text=GREETING)
                        else:
                            state = 'listen'
                            await self._listen(ws)
                    else:
                        self._interrupt(rid, 'wake_word')
                        await self._send_event(ws, 'response.cancel')
                        return 'listen'
        finally:
            if wait_prompt is not None:
                wait_prompt.close()
            self._set_audio_mode('off')
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)

    def _interrupt(self, rid, reason):
        self._finish_speech_marks('interrupted:'+reason)
        if rid is not None:
            if reason=='terminal_command' and self.gesture_enabled and self.gestures is not None:self.gestures.submit('cancel',rid,reason='conversation_answer_interrupted')
            self.discarded.add(rid)
            self.speaker.cancel(rid, reason)
            self.on_event(dict(type='response.done', response={'id': rid, 'status': 'cancelled'}))
        self._discard_microphone()
        self.wake.reset()
        self.report('doubao.interrupt', '已停止本轮回复。', reason=reason)
