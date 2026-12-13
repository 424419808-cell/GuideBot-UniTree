"""Qwen native realtime cloud over the shared M260C policy."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import math
import uuid
import wave
import threading
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from GuideBot.configuration import USER_CONFIG_DIRECTORY
from GuideBot.conversation.m260c import M260CSession, CloudResponseIdleTimeout, audio_settings
from GuideBot.conversation.knowledge import read_conversation_prompt
from GuideBot.conversation.providers.qwen.protocol import QwenDialogue, MODEL, settings as credentials

from GuideBot.conversation.providers.qwen.voiceprint import (
    ConversationHistory, EnrollmentConfig, OSSVoiceprintStorage, QwenDialogueRouter, VoiceprintEnrollment,
)

CONFIG = USER_CONFIG_DIRECTORY/'conversation/providers/qwen/config/realtime.json'


def settings(options):
    cfg = json.loads(CONFIG.read_text(encoding='utf-8'))
    rate = cfg.get('speech_rate', 1.0)
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or not .5 <= rate <= 2:
        raise ValueError('Qwen speech_rate must be a finite number in 0.5..2.0')
    if cfg.get('turn_mode', 'smart_turn_v2') not in ('smart_turn_v2', 'server_vad'):
        raise ValueError('Invalid Qwen turn_mode')
    if type(cfg.get('enable_search', True)) is not bool:
        raise ValueError('Qwen enable_search must be boolean')
    if not isinstance(cfg.get('voice'), str) or not cfg['voice'].strip():
        raise ValueError('Qwen voice must be nonempty')
    if options.get('sync_knowledge_before_start'):
        raise ValueError('Qwen uses local prompt knowledge, not StepFun retrieval sync')
    gate = cfg.setdefault('answer_after_final_asr', False)
    timeout = cfg.setdefault('final_asr_timeout_s', 5)
    history = cfg.setdefault('max_history_turns', 50)
    vocabulary = cfg.setdefault('vocabulary', {})
    if type(gate) is not bool:
        raise ValueError('Qwen answer_after_final_asr must be boolean')
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise ValueError('Qwen final_asr_timeout_s must be in (0, 30]')
    if type(history) is not int or not 1 <= history <= 50:
        raise ValueError('Qwen max_history_turns must be an integer in 1..50')
    if not isinstance(vocabulary, dict) or len(vocabulary) > 2000:
        raise ValueError('Qwen vocabulary must be an object with at most 2000 hotwords')
    for word, weight in vocabulary.items():
        if not word.strip() or word != word.strip() or not word.isprintable():
            raise ValueError('Qwen vocabulary contains an invalid hotword')
        if type(weight) is not int or weight not in (1, 2, 3, 4, 5, 50):
            raise ValueError(f'Qwen vocabulary weight for {word!r} must be 1..5 or 50')
    if sum(weight == 50 for weight in vocabulary.values()) > 50:
        raise ValueError('Qwen vocabulary supports at most 50 super hotwords')
    consultant = options.get('prompt_task', 'consultant') == 'consultant'
    if consultant and 'consultant_turn_mode' in cfg:
        cfg['turn_mode'] = cfg['consultant_turn_mode']
        if cfg['turn_mode'] not in ('smart_turn_v2', 'server_vad'):
            raise ValueError('Invalid Qwen consultant_turn_mode')
    limits = cfg.get('consultant_timeouts', {})
    defaults = dict(commit_s=5, first_response_s=25, later_response_s=12, content_s=25, search_s=60)
    if not isinstance(limits, dict) or limits.keys() - defaults.keys() or any(
            type(value) not in (int, float) or not 0 < value <= 120 for value in limits.values()):
        raise ValueError('Invalid Qwen consultant_timeouts')
    cfg['consultant_timeouts'] = dict(defaults, **limits) if consultant else {}
    if not consultant:
        cfg.update(answer_after_final_asr=False, vocabulary={})
    routing = cfg.setdefault('consultant_fact_routing', False)
    if type(routing) is not bool:
        raise ValueError('Qwen consultant_fact_routing must be boolean')
    if not consultant:
        cfg['consultant_fact_routing'] = False
    elif routing:
        if not gate:
            raise ValueError('Qwen consultant_fact_routing requires answer_after_final_asr')
        for term in ('珠海', '香洲区', '南屏科技工业园', '香洲创港中心', '香企驿站',
                     '注册登记', '融资对接', '人才招聘', '人大代表联络站', '人才公寓'):
            vocabulary.setdefault(term, 5)
        if len(vocabulary) > 2000:
            raise ValueError('Qwen vocabulary including local names exceeds 2000 hotwords')
    enrollment = cfg.get('voiceprint_enrollment', {})
    cfg['voiceprint_enrollment'] = enrollment if consultant else {}
    result = credentials()
    cfg.setdefault('speech_rate', 1.0)
    cfg.setdefault('turn_mode', 'smart_turn_v2')
    cfg.setdefault('enable_search', True)
    result.update(cfg, instructions=read_conversation_prompt(provider='qwen', task=options.get('prompt_task', 'consultant')),
                  knowledge='', vector_store_id=None, audio=audio_settings(),
                  greeting=True, hotwords=list(cfg['vocabulary']), lead_ms=0)
    result['audio'].update(listen_denoise=True, listen_agc=True)
    return result


class QwenM260CSession(M260CSession):
    input_commit_events = True
    final_asr_is_endpoint = False

    def __init__(self, *args, qwen, **kwargs):
        self.qwen = qwen
        self._enrollment = None
        self.answer_after_final_asr = qwen.get('answer_after_final_asr', False)
        if self.answer_after_final_asr:
            kwargs['force_submit'] = True
        super().__init__(*args, provider_options=qwen, **kwargs)
        if self.answer_after_final_asr and self.endpoint is None:
            raise RuntimeError('Qwen answer_after_final_asr requires a local SpeechEndpoint')

    def _playback_event(self, kind, **details):
        super()._playback_event(kind, **details)
        enrollment = getattr(self, '_enrollment', None)
        loop = getattr(self, 'loop', None)
        if kind == 'playback.started' and enrollment is not None and loop is not None:
            loop.call_soon_threadsafe(enrollment.playback_started, details.get('response_id'))

    def _dialog_instructions(self):
        date = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        return super()._dialog_instructions().replace('{beijing_date}', date)

    def _speech_configuration(self, requested_voice):
        return self.qwen['voice'], self.qwen['speech_rate']

    def _start_transport(self):
        self.thread = threading.Thread(target=self._run_doubao, name='qwen-m260c', daemon=True)
        self.thread.start()

    def report(self, stage, message, *args, **kwargs):
        return super().report(stage.replace('doubao.', 'qwen.'), message.replace('豆包', 'Qwen'), *args, **kwargs)

    def _ready_message(self):
        return super()._ready_message().replace('豆包', 'Qwen').replace('小创', ' / '.join(self.audio_options['wake_words']))

    def _decode(self, message):
        event = json.loads(message)
        if event['type'] == 'error':
            if (event.get('error') or {}).get('code') == 'response_idle_timeout':
                enrollment = getattr(self, '_enrollment', None)
                if enrollment and enrollment.active:
                    raise ConnectionError('Qwen enhanced session idle timeout')
                raise CloudResponseIdleTimeout('Qwen response_idle_timeout')
            raise RuntimeError('Qwen: '+str(event.get('error', event)).replace(self.secret, '<REDACTED>'))
        return event

    def _qwen_tools(self):
        return None

    def _qwen_tool_handler(self):
        return None

    async def _open_qwen_dialogue(self, *, observer=None, wire=None, voiceprint=False, turn_mode=None):
        ws = await connect(self.provider_options['url'], additional_headers={'Authorization': 'Bearer '+self.secret},
                           open_timeout=self.handshake_timeout_s, close_timeout=1, max_size=2**24)
        router = None
        if self.qwen.get('consultant_fact_routing'):
            from GuideBot.task.consultant.routing import ConsultantRouter
            router = ConsultantRouter(public_search=self.qwen['enable_search'])
        turn_mode = 'smart_turn_v2' if voiceprint else turn_mode or self.provider_options['turn_mode']
        try:
            return QwenDialogue(ws, trace=self._audio_trace, secret=self.secret,
                turn_mode=None if self.force_submit else turn_mode,
                speech_rate=self.speech_speed, enable_search=self.provider_options['enable_search'],
                tools=self._qwen_tools(), tool_handler=self._qwen_tool_handler(),
                answer_after_final_asr=self.answer_after_final_asr,
                vocabulary=self.qwen.get('vocabulary'), turn_router=router,
                max_history_turns=self.qwen.get('max_history_turns', 50), wire=wire, event_observer=observer,
                invalid_turn_recovery=bool(self.qwen.get('consultant_timeouts'))
                and not getattr(self, 'idle_after_reply', False)
                and getattr(self, '_initial_dialog_state', lambda: 'wake')() == 'listen')
        except BaseException:
            await ws.close()
            raise

    def _start_enrollment(self):
        try:
            config = EnrollmentConfig(**getattr(self, 'qwen', {}).get('voiceprint_enrollment', {}))
        except (TypeError, ValueError):
            self.report('qwen.voiceprint.disabled', '声纹配置无效。', reason='invalid_config')
            return None
        if not config.enabled:
            if getattr(self, 'qwen', {}).get('voiceprint_enrollment'):
                self.report('qwen.voiceprint.disabled', '本次会话未启用声纹注册。', reason='configuration_disabled')
            return None
        if self.idle_after_reply or self._initial_dialog_state() != 'listen':
            reason = 'outside_consultation'
        elif self.diagnose_audio and not getattr(self, 'allow_voiceprint_with_diagnostics', False):
            reason = 'audio_diagnostics_enabled'
        elif self.force_submit:
            reason = 'requires_automatic_endpointing'
        elif not config.single_visitor:
            reason = 'single_visitor_required'
        else:
            try:
                storage = OSSVoiceprintStorage()
            except Exception as error:
                self.report('qwen.voiceprint.storage_unavailable', '声纹临时存储不可用。',
                            reason=type(error).__name__)
                return None
            return VoiceprintEnrollment(self, config, storage)
        self.report('qwen.voiceprint.disabled', '本次会话未启用声纹注册。', reason=reason)
        return None

    async def _dialogue(self):
        if getattr(self, 'local_task_wake', False):
            await self._local_task_wake()
            return
        self._enrollment = self._start_enrollment()
        self._hybrid_history = None
        if getattr(self, 'qwen', {}).get('hybrid_endpointing'):
            self._hybrid_history = (self._enrollment.history if self._enrollment else
                                    ConversationHistory(self.qwen.get('max_history_turns', 50)))
        try:
            await super()._dialogue()
        finally:
            if self._enrollment:
                await self._enrollment.close_candidate()
                self._enrollment = None

    def _make_wait_prompt(self):
        if getattr(self, 'provider_options', {}).get('consultant_wait_prompt') and not self.idle_after_reply:
            from GuideBot.conversation.providers.qwen.wait_prompt import ConsultantWaitPrompt
            return ConsultantWaitPrompt(self.speaker, self.report)
        return None

    async def _play_retry_prompt(self):
        await self._play_local_prompt('consultant_retry')

    async def _play_local_prompt(self, name, *, filename='audio.wav', cancelled=None):
        from GuideBot.configuration import REPO
        with wave.open(str(REPO/'assets/audio'/name/filename), 'rb') as audio:
            pcm = audio.readframes(audio.getnframes())
        response_id = uuid.uuid4().hex
        self.speaker.feed_pcm16(response_id, pcm)
        self.speaker.finish(response_id)
        deadline = self.loop.time() + 5
        try:
            while response_id in self.speaker.pending_response_ids():
                if self.stopping.is_set() or (cancelled is not None and cancelled()):
                    self.speaker.cancel(response_id, name + '_cancelled')
                    break
                if self.loop.time() >= deadline:
                    self.speaker.cancel(response_id, name + '_playback_timeout')
                    break
                await asyncio.sleep(.02)
        except asyncio.CancelledError:
            self.speaker.cancel(response_id, name + '_cancelled')
            raise

    def _recover_active_transport(self):
        enrollment = self._enrollment
        if enrollment and enrollment.active:
            enrollment.active = False
            enrollment.recovering = True
            enrollment.report('fallback', reason='active_transport_disconnected')
            return True
        return False

    async def _before_next_listen(self, ws, receiver):
        if getattr(self, '_hybrid_history', None) and ws.active.turn_mode == 'server_vad':
            return await self._switch_to_semantic_turn(ws, receiver)
        if isinstance(ws, QwenDialogueRouter) and self._enrollment:
            return await self._enrollment.switch(ws, receiver)
        return False

    async def _prepare_semantic_dialogue(self):
        history, enrollment = self._hybrid_history, self._enrollment
        candidate = await self._open_qwen_dialogue(
            observer=enrollment.observe if enrollment else history.observe,
            wire=enrollment.wire if enrollment else None, turn_mode='smart_turn_v2')
        try:
            updated = await asyncio.wait_for(
                candidate.initialize(self._dialog_instructions(), self.voice), self.dialog_timeout_s)
            self.report('qwen.semantic_preconnect_ready', '语义判停候选连接已就绪。')
            return candidate, updated
        except BaseException:
            await candidate.close()
            raise

    async def _switch_to_semantic_turn(self, router, receiver):
        history, enrollment = self._hybrid_history, self._enrollment
        pending = getattr(self, '_semantic_preconnect', None)
        if pending is not None and not pending.done():
            return False
        self._semantic_preconnect = None
        candidate = None
        phase = 'connect'
        started = self.loop.time()
        self.report('qwen.semantic_switch_started', '首轮播报结束，正在切换语义判停。')
        try:
            candidate, updated = pending.result() if pending is not None else await self._prepare_semantic_dialogue()
            self._decode(json.dumps(updated))
            phase = 'history_sync'
            if history.awaiting_transcript:
                await asyncio.wait({receiver}, timeout=.5)
            await asyncio.wait_for(history.sync(candidate, set()), 5)
            candidate.phase = router.active.phase
            phase = 'handoff'
            old = await router.switch_to(candidate, receiver)
            candidate = None
            self.session = updated['session']
            try:
                await old.close()
            except Exception as error:
                self.report('qwen.semantic_cleanup_failed', '首轮连接清理失败。',
                            error_type=type(error).__name__)
            self.report('qwen.semantic_turn_ready', '已切换到语义判停，请继续提问。',
                        turn_detection=self.session.get('turn_detection'),
                        history_pairs=len(history.pairs), duration_s=self.loop.time()-started,
                        history_pending=history.awaiting_transcript)
            return True
        except Exception as error:
            self.report('qwen.semantic_switch_failed', '语义判停切换失败。',
                        phase=phase, error_type=type(error).__name__)
            return False
        finally:
            if candidate is not None:
                try:
                    await candidate.close()
                except Exception as error:
                    self.report('qwen.semantic_cleanup_failed', '候选连接清理失败。',
                                error_type=type(error).__name__)

    @asynccontextmanager
    async def _connected_dialog(self):
        dialogue = None
        for attempt in range(1, self.connect_attempts+1):
            self.report('qwen.connecting', f'正在连接Qwen（{attempt}/{self.connect_attempts}）。')
            try:
                enrollment = getattr(self, '_enrollment', None)
                hybrid_history = getattr(self, '_hybrid_history', None)
                mode_override = {}
                if hybrid_history:
                    mode_override['turn_mode'] = 'smart_turn_v2' if self.current_turn else 'server_vad'
                dialogue = await self._open_qwen_dialogue(
                    **mode_override,
                    observer=(enrollment.history.observe if enrollment.recovering else enrollment.observe)
                    if enrollment else hybrid_history.observe if hybrid_history else None,
                    wire=enrollment.wire if enrollment and not enrollment.recovering else None)
                self.report('qwen.handshake_ready', 'Qwen加密连接已建立。')
                event = await asyncio.wait_for(dialogue.initialize(self._dialog_instructions(), self.voice), self.dialog_timeout_s)
                self._decode(json.dumps(event))
                self.session = event['session']
                if enrollment and enrollment.recovering:
                    try:
                        await asyncio.wait_for(enrollment.history.sync(dialogue, set()), 5)
                    except (RuntimeError, asyncio.TimeoutError, OSError, ConnectionClosed):
                        enrollment.report('history_sync_failed', reason='recovery')
                        raise ConnectionError('Qwen recovery history sync failed') from None
                self.report('qwen.dialog_ready', 'Qwen云端会话已就绪。',
                            model=MODEL, turn_detection=event.get('session', {}).get('turn_detection'),
                            speech_rate=self.speech_speed, native_search=self.provider_options['enable_search'],
                            answer_after_final_asr=self.answer_after_final_asr,
                            max_history_turns=self.qwen.get('max_history_turns', 50),
                            confirmed_history_turns=self.session.get('max_history_turns'),
                            hotword_count=len(dialogue.vocabulary),
                            hotwords_confirmed=dialogue.hotwords_confirmed)
                break
            except (asyncio.TimeoutError, OSError, ConnectionClosed, InvalidHandshake):
                if dialogue is not None:
                    await dialogue.close()
                    dialogue = None
                if attempt == self.connect_attempts:
                    raise
                await asyncio.sleep(attempt)
            except BaseException:
                if dialogue is not None:
                    await dialogue.close()
                raise
        transport = QwenDialogueRouter(dialogue) if enrollment or hybrid_history else dialogue
        if getattr(self, 'arrival_audio_gate', None) is not None and hybrid_history and dialogue.turn_mode == 'server_vad':
            self._semantic_preconnect = asyncio.create_task(self._prepare_semantic_dialogue())
        try:
            yield transport
        finally:
            pending = getattr(self, '_semantic_preconnect', None)
            self._semantic_preconnect = None
            if pending is not None:
                pending.cancel()
                results = await asyncio.gather(pending, return_exceptions=True)
                if isinstance(results[0], tuple):
                    await results[0][0].close()
            if transport is not None:
                try:
                    await transport.close()
                finally:
                    if getattr(self, '_enrollment', None):
                        await self._enrollment.close_candidate()


    def stop(self):
        result = super().stop()
        result.update(model=MODEL, voice_provider='qwen', cloud_rate=24000,
                      frontend_rate=16000, speech_rate=self.speech_speed)
        return result
