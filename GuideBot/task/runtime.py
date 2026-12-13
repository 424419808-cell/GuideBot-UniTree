"""Compose competition tasks with existing ROS-managed voice and playback services."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading
import time
import uuid
import wave

from GuideBot.asset_store import AssetStore
from GuideBot.configuration import REPO
from GuideBot.navigation.navigator import Navigator, validate_waypoints
from GuideBot.task.context import TaskContext
from GuideBot.task.runner import TaskRunner

REQUIRED_ASSETS = {
    1: ['consultant_point0_welcome','consultant_point1_arrival'],
    2: ['guide_point1_sandbox', 'guide_point2_company_wall'],
    3: ['elevator_point3_departure'],
}


def tour_resume_mode():
    mode = os.getenv('GUIDEBOT_TOUR_RESUME_MODE', 'hybrid')
    if mode not in {'hybrid', 'legacy'}:
        raise ValueError('GUIDEBOT_TOUR_RESUME_MODE must be hybrid or legacy')
    return mode


def preflight(options):
    assets = AssetStore()
    issues = []
    for task in ([options['task']] if options.get('task') else [1, 2, 3]):
        for ident in REQUIRED_ASSETS[task]:
            try:
                asset = assets.get(ident)
                if task == 2 and tour_resume_mode() == 'hybrid':
                    from GuideBot.task.guide.resume_planner import ResumePlanner
                    ResumePlanner(asset['path'] / 'timestamps.json',
                                  cuts_file=asset['path'] / 'resume_cuts.json')
            except (OSError, ValueError, KeyError) as error:
                issues.append(str(error))
    from GuideBot.navigation.assets import load_navigation
    navigation = load_navigation()
    try:
        validate_waypoints(navigation, options.get('task'))
    except ValueError as error:
        issues.append(str(error))
    provider = options.get('voice_provider') or 'qwen'
    for task in ([options['task']] if options.get('task') else [1, 2, 3]):
        if task == 3:
            continue
        profile = REPO / 'GuideBot/task' / {1:'consultant',2:'guide'}[task] / 'providers' / provider
        if not (profile / 'prompt.md').is_file():
            issues.append('Missing prompt: ' + str(profile))
        try:
            tools = json.loads((profile / 'skills.json').read_text())['tools']
            if not isinstance(tools, list) or any(t not in {'search','tour_resume'} for t in tools):
                raise ValueError('Invalid tool whitelist: ' + str(profile))
            if task == 2 and 'tour_resume' not in tools:
                raise ValueError('Guide task requires tour_resume')
            if task == 2:
                from GuideBot.task.guide.skills import resume_tool
                resume_tool(provider)
                if provider == 'qwen':
                    from GuideBot.task.guide.assets import wav_info
                    wav_info((REPO / 'assets/audio/guide_resume_transition/audio.wav').read_bytes(),
                             max_duration_s=5)
        except (OSError, ValueError, KeyError) as error:
            issues.append(str(error))
    if issues:
        raise ValueError('比赛资源尚未就绪：\n- ' + '\n- '.join(issues))
    return dict(navigation=navigation)


class TourNavigation:
    def __init__(self, navigator, emit):
        self.navigator, self.emit = navigator, emit
        self.thread = None
        self.preload_narration = None

    def go_to(self, point_id, task_id):
        def run():
            try:
                self.navigator.navigate({'point_1':'point1','point_2':'point2'}[point_id],
                                        load_arrival=self.preload_narration)
                self.emit('arrived', point_id=point_id, task_id=task_id)
            except Exception as error:
                self.emit('fault', reason=str(error))
        self.thread = threading.Thread(target=run, daemon=True, name='task-guide-navigation')
        self.thread.start()

    def cancel(self):
        if self.thread is not None and self.thread.is_alive():
            self.navigator.stopping.set()

    def arrived(self, *args):
        raise ValueError('Arrival must be confirmed by navigation')


class TaskConversation:
    def __init__(self, owner):
        self.owner = owner
        self.count = 0
        self.preloaded_recording = None
        self.consultation_preparation = None

    def _options(self, task):
        from runtime.app.services import prepare
        options = dict(self.owner.options, service='conversation', prompt_task=task)
        prepared = prepare(options)
        resources=getattr(self.owner,'audio_resources',None)
        if resources is not None:prepared['_resident_audio']=resources
        provider = options['voice_provider']
        profile = REPO / 'GuideBot/task' / task / 'providers' / provider
        prepared['instructions'] = (profile / 'prompt.md').read_text(encoding='utf-8')
        tools = json.loads((profile / 'skills.json').read_text())['tools']
        prepared['web_search'] = 'search' in tools and prepared.get('web_search', False)
        prepared['enable_search'] = 'search' in tools and prepared.get('enable_search', False)
        if task == 'consultant' and provider == 'qwen':
            prepared['consultant_wait_prompt'] = True
        if 'search' not in tools:
            prepared['search'] = {}
        return options, prepared

    def _directory(self, prefix):
        self.count += 1
        path = self.owner.directory / ('{:02d}-{}'.format(self.count, prefix))
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _run(self, session, finished, readiness_prompt=None, preparation=None):
        timestamps=getattr(session,'timestamps',None)
        if timestamps is not None:
            session.timestamps=self.owner.timestamp_runtime.lease(timestamps,session._alignment_event)
        if preparation is None:
            self.owner.current = session
        startup_gate = getattr(self.owner, 'startup_gate', None)
        if startup_gate is not None and not startup_gate.released.is_set():
            session.startup_gate = startup_gate
        if readiness_prompt is not None:
            session.listening_gate = threading.Event()
            session._ready_message = lambda: '到达提示语已结束，问答收听已开放。'
        original_report = getattr(session,'report',lambda *a,**k:None)
        def report(stage, message, *args, **fields):
            result=original_report(stage,message,*args,**fields)
            if stage.endswith('.first_uplink'):
                self.owner.event('voice.input_ready',provider=self.owner.options['voice_provider'],
                    stage=session.directory.name,turn=fields.get('turn'),criterion='cloud_initialized_and_first_pcm_upload_completed')
            return result
        session.report = report
        try:
            session.start()
            if preparation is not None:
                while not preparation['arrived'].wait(.05):
                    if preparation['cancelled'].is_set() or self.owner.stopping.is_set():
                        return
                    if session.stopping.is_set():
                        raise RuntimeError('Question session preconnection failed: ' + '; '.join(session.errors))
                self.owner.current = session
                session.arrival_audio_gate.set()
            if readiness_prompt is not None:
                # Cloud handshake/audio startup overlap the fixed announcement.
                # The input gate keeps speaker pickup out of the cloud buffer.
                self.play(readiness_prompt)
                session.listening_gate.set()
            if timestamps is not None:
                self.owner.event('timestamps.stage_started',**self.owner.timestamp_runtime.status())
            resources=getattr(self.owner,'audio_resources',None)
            if resources is not None:self.owner.event('audio.resources',**resources.status())
            deadline = time.monotonic() + session.startup_timeout_s
            ready = session.ready
            if getattr(session, 'listen_ready', None) is not None and session._initial_dialog_state() == 'listen':
                ready = session.listen_ready
            while not ready.wait(.05):
                if self.owner.stopping.is_set() or session.stopping.is_set():
                    raise RuntimeError('Voice stage stopped before ready')
                if time.monotonic() > deadline:
                    raise TimeoutError('Voice stage readiness timed out')
            while not finished.wait(.05):
                if self.owner.stopping.is_set():
                    raise InterruptedError('Competition stopped')
                if session.stopping.is_set():
                    raise RuntimeError('Voice stage ended unexpectedly: ' + '; '.join(session.errors))
        finally:
            result = session.stop()
            if timestamps is not None:
                self.owner.event('timestamps.stage_detached',**self.owner.timestamp_runtime.status())
            (session.directory / 'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
            if self.owner.current is session:
                self.owner.current = None
        if session.errors:
            raise RuntimeError('; '.join(session.errors))

    def _wake_stage(self, task, listening, readiness_prompt=None, preparation=None):
        from GuideBot.conversation.session import build_session
        options, prepared = self._options(task)
        prepared['greeting'] = False
        prepared['audio']['listen_wake'] = listening
        if task == 'consultant' and listening:
            if options.get('voice_provider') == 'qwen':
                if options.get('diagnose_audio') is None:
                    options['diagnose_audio'] = False
                prepared['hybrid_endpointing'] = not (
                    options.get('force_submit') or prepared.get('answer_after_final_asr'))
            from GuideBot.task.consultant.wake import configure_exit
            configure_exit(prepared)
        session = build_session(options, self._directory('consultation' if listening else 'wait-wake'), prepared,
                                self.owner.gesture_factory)
        finished = threading.Event()
        session.task_wake_callback = lambda state: finished.set()
        session.detect_listen_wake = listening
        session._initial_dialog_state = lambda: 'listen' if listening else 'wake'
        if task == 'consultant' and listening:
            session._ready_message = lambda: '任务一问答已就绪，请直接提问；聆听时说“小波小波”结束问答，回复期间不打断。'
        if task == 'consultant' and options.get('voice_provider') == 'qwen':
            session.local_task_wake = not listening
            if preparation is not None:
                session.arrival_audio_gate = threading.Event()
        if preparation is None:
            self._run(session, finished, readiness_prompt=readiness_prompt)
        else:
            self._run(session, finished, readiness_prompt=readiness_prompt, preparation=preparation)

    def wait_wake(self, task):
        self._wake_stage(task, False)

    @contextmanager
    def prepare_consultation(self):
        if self.owner.options.get('voice_provider') != 'qwen':
            yield
            return

        preparation = dict(arrived=threading.Event(), cancelled=threading.Event(), error=None)
        arrival = AssetStore().get('consultant_point1_arrival')

        def run():
            try:
                self._wake_stage('consultant', True, readiness_prompt=arrival, preparation=preparation)
            except Exception as error:
                preparation['error'] = error

        thread = threading.Thread(target=run, name='point1-question-preconnection', daemon=True)
        preparation['thread'] = thread
        self.consultation_preparation = preparation
        thread.start()
        try:
            yield
        finally:
            preparation['cancelled'].set()
            thread.join()
            self.consultation_preparation = None

    def questions_until_wake(self, task):
        preparation = self.consultation_preparation if task == 'consultant' else None
        if preparation is not None:
            preparation['arrived'].set()
            preparation['thread'].join()
            if preparation['error'] is not None:
                raise preparation['error']
            return
        arrival = AssetStore().get('consultant_point1_arrival') if task == 'consultant' else None
        self._wake_stage(task, True, readiness_prompt=arrival)

    def preload_recording(self, asset):
        transport = getattr(self.owner, 'shared_transport', None)
        if transport is not None:
            rid = uuid.uuid4().hex
            transport.load_prepared(rid, asset['actions'])
            self.preloaded_recording = asset['id'], rid

    def play(self, asset):
        from GuideBot.conversation.playback import StreamingSpeaker
        from GuideBot.actions.catalog import Catalog
        directory = self._directory(asset['id'])
        done = threading.Event()
        errors = []
        stopping = threading.Event()
        gestures = None
        preloaded = self.preloaded_recording
        if preloaded is not None and preloaded[0] == asset['id']:
            rid = preloaded[1]
            self.preloaded_recording = None
        else:
            preloaded = None
            rid = uuid.uuid4().hex
        preparation_started = threading.Event()
        destination = {'consultant_point0_welcome': 'point1',
                       'elevator_point3_departure': 'point3'}.get(asset['id'])
        navigator = getattr(self.owner, 'navigator', None)
        release_thread = None
        released_in_tail = threading.Event()

        def release_in_tail():
            try:
                while not done.wait(.02):
                    if self.owner.stopping.is_set():
                        return
                    if speaker.estimated_played_seconds(rid) >= last_action_end:
                        if gestures is not None:
                            gestures.quiesce_for_navigation(rid)
                        navigator.release_upper_body()
                        released_in_tail.set()
                        return
            except Exception as exc:
                error(exc)

        def event(kind, **fields):
            if kind == 'playback.started' and not preparation_started.is_set():
                preparation_started.set()
                if destination and navigator is not None:
                    try:navigator.prepare(destination)
                    except Exception as exc:error(exc)
            if gestures is not None:
                if kind == 'playback.started':
                    gestures.submit('playback', rid, origin=time.monotonic())
            if kind == 'playback.drained_estimated':
                done.set()
        def error(value):
            errors.append(str(value)); done.set()
        speaker = StreamingSpeaker(stopping, error, chunk_ms=200,
                                   gain=float(os.getenv('G1_SPEAKER_GAIN','1.5')), on_event=event)
        resources=getattr(self.owner,'audio_resources',None)
        if resources is not None:speaker.client_factory=resources.speaker_client
        try:
            if self.owner.gesture_factory:
                gestures = self.owner.gesture_factory(directory, lambda *a, **kw: None, catalog=Catalog(),
                    execution_mode='robot' if self.owner.options.get('gesture_backend') == 'unitree' else 'simulation')
                gestures.start()
            if not speaker.start():
                raise RuntimeError('Speaker failed to start')
            gate = getattr(self.owner, 'startup_gate', None)
            if gate is not None and not gate.released.is_set():
                gate.prepare(speaker, lambda:not self.owner.stopping.is_set() and not errors,
                             lambda:print('[session][ready] 已就绪，开始执行本站任务。',flush=True))
                try:
                    while not gate.released.wait(.02):
                        if self.owner.stopping.is_set() or errors:
                            raise InterruptedError('Stopped before final startup confirmation')
                finally:gate.withdraw(speaker)
            self.owner.event('recording.started',asset=asset['id'],audio_sha256=asset['manifest']['audio_sha256'])
            if gestures is not None and preloaded is None:
                loader = getattr(type(gestures), 'load_prepared', None)
                if callable(loader):
                    loader(gestures, rid, asset['actions'])
                else:
                    gestures.submit('prepared', rid, text=json.dumps(asset['actions'], ensure_ascii=False))
            if destination and navigator is not None and getattr(navigator, 'release', None):
                from GuideBot.task.guide.gestures import validate_segment
                timings = []
                validate_segment(asset['actions'], Catalog(), timings=timings)
                last_action_end = max((row['deadline_s'] for row in timings), default=.02)
                release_thread = threading.Thread(target=release_in_tail, daemon=True,
                                                  name='recording-upper-body-release')
                release_thread.start()
            with wave.open(str(asset['audio'])) as stream:
                if (stream.getnchannels(),stream.getsampwidth(),stream.getframerate()) != (1,2,24000):
                    raise ValueError('Recording requires mono PCM16 at 24000 Hz')
                while True:
                    pcm = stream.readframes(24000)
                    if not pcm:
                        break
                    speaker.feed(rid, pcm)
            speaker.finish(rid)
            while not done.wait(.05):
                if self.owner.stopping.is_set():
                    raise InterruptedError('Competition stopped')
            if release_thread is not None:
                release_thread.join()
            if errors:
                raise RuntimeError('; '.join(errors))
            if gestures is not None and (release_thread is None or not released_in_tail.is_set()):
                # Task 1/3 navigate immediately after this method returns.
                # Keep ownership until the persistent scheduler acknowledges
                # that it has cancelled the recording's remaining work.
                gestures.quiesce_for_navigation(rid)
            self.owner.event('recording.finished',asset=asset['id'])
        finally:
            speaker.close()
            if gestures is not None:
                gestures.close()

    def guide(self, first, second, navigation):
        from GuideBot.task.guide.assets import wav_info
        from GuideBot.task.guide.function_resume import FunctionResumeMixin
        from GuideBot.task.guide.qwen import QwenTourSession
        from GuideBot.task.guide.stepfun import StepFunTourSession
        from GuideBot.task.guide.doubao import DoubaoTourSession
        options, prepared = self._options('guide')
        provider = options['voice_provider']
        parent = {'qwen':QwenTourSession,'stepfun':StepFunTourSession,'doubao':DoubaoTourSession}[provider]
        session_type = type('FunctionResumeSession', (FunctionResumeMixin, parent), {})
        directory = self._directory('guide')
        scenes = {'point_1':first, 'point_2':second}
        if options.get('fast'):
            from GuideBot.task.guide.fast import clip_scene
            scenes = {key: clip_scene(asset, directory / 'fast' / key, departure=key == 'point_1')
                      for key, asset in scenes.items()}
        points = [dict(id=key,name=asset['id'],script=asset['text'],segments=[dict(key=key,text=asset['text'],start=0,end=len(asset['text']))]) for key,asset in scenes.items()]
        bundle = dict(definition=dict(points=points,bundle_id='competition-guide-scenes'),
            path=REPO/'assets',max_duration_s=600,
            audio={key:wav_info(asset['audio'].read_bytes(),max_duration_s=600) for key,asset in scenes.items()},
            audio_paths={key:asset['audio'] for key,asset in scenes.items()})
        extra = {provider if provider != 'stepfun' else 'stepfun':prepared}
        session = session_type(prepared['secret'],directory,bundle,prepared['instructions'],
            '当前点位：{point_name}\n当前讲稿：{script}',scene_assets=scenes,
            resume_mode=tour_resume_mode(),
            navigator_factory=lambda emit:TourNavigation(navigation,emit),
            force_submit=bool(options.get('force_submit')),gestures=bool(self.owner.gesture_factory),
            gesture_backend=options.get('gesture_backend') or 'simulated',
            gesture_service_factory=self.owner.gesture_factory,diagnose_audio=options.get('diagnose_audio') is not False,**extra)
        session.departure_release = navigation.release_upper_body if navigation.release else None
        session.departure_prepare = lambda: navigation.prepare('point2',before_prepare=session.pause_for_navigation)
        session.navigator.preload_narration = session.preload_next_narration
        session.gesture_cache_status = None
        self._run(session,session.task_completed)


class CompetitionSession:
    startup_timeout_s = 75

    def __init__(self, options, directory, prepared, gesture_factory):
        self.options, self.directory = options, Path(directory)
        self.prepared, self.raw_gesture_factory = prepared, gesture_factory
        self.shared_transport = None
        self.gesture_callback = None
        self.gesture_factory = self._gesture_factory if gesture_factory else None
        self.ready, self.stopping = threading.Event(), threading.Event()
        self.current = self.thread = self.navigator = self.motion_runtime = None
        self.completed = False
        self.started_at = time.monotonic()
        self.errors = []
        self.log_lock = threading.Lock()
        from GuideBot.conversation.alignment.resident import ResidentTimestamps
        self.timestamp_runtime=ResidentTimestamps(self.directory/'timestamp-runtime')
        from GuideBot.conversation.processing.resident import ResidentAudio
        self.audio_resources=ResidentAudio()
        self.stationary_stack=None

    def _before_navigation(self):
        if self.current is not None:self.current.pause_for_navigation()

    def _after_navigation(self):
        if self.current is not None:self.current.resume_after_navigation()

    def _gesture_factory(self, directory, callback, **kwargs):
        self.gesture_callback = callback
        if self.shared_transport is None:
            self.shared_transport = self.raw_gesture_factory(self.directory, self._gesture_event, **kwargs)
        return SharedGestureHandle(self.shared_transport)

    def _gesture_event(self, kind, **fields):
        if kind == 'gesture.transport_lost':
            self.fail(RuntimeError('Competition gesture transport lost'))
        callback = self.gesture_callback
        if callback:
            callback(kind, **fields)

    def event(self, kind, **fields):
        row = dict(event=kind, elapsed=round(time.monotonic()-self.started_at,3), monotonic=time.monotonic(), **fields)
        with self.log_lock:
            with (self.directory / 'task-events.jsonl').open('a') as output:
                output.write(json.dumps(row,ensure_ascii=False)+'\n')
        print('[{}] {}'.format(kind, json.dumps(fields,ensure_ascii=False)),flush=True)

    def _run(self):
        try:
            checkpoint=self.options.get('navigation_initialization',{}).get('checkpoint')
            extra={}
            if checkpoint:
                from GuideBot.navigation.lifecycle import StationaryStack
                self.stationary_stack=StationaryStack(self.prepared['navigation'],checkpoint,self.event,stopping=self.stopping)
                extra=dict(lifecycle=self.stationary_stack,before_move=self._before_navigation,after_move=self._after_navigation)
            self.navigator = Navigator(self.prepared['navigation'],self.directory,self.stopping,
                self.options.get('task'),
                release=self.motion_runtime.release if self.motion_runtime else None,
                acquire=self.motion_runtime.acquire if self.motion_runtime else None,**extra)
            context = TaskContext(self.navigator, TaskConversation(self), AssetStore(), self.event, stopping=self.stopping)
            self.ready.set()
            TaskRunner(context,self.options.get('task')).run()
            self.completed = True
        except InterruptedError:
            pass
        except Exception as error:
            self.fail(error)
        finally:
            try:
                if self.navigator:
                    self.navigator.close()
            finally:
                try:self.timestamp_runtime.close()
                finally:
                    self.audio_resources.close()
                    self.stopping.set()

    def start(self):
        self.directory.mkdir(parents=True,exist_ok=True)
        # ROS starts host health checks as soon as the task scheduler is ready.
        # Stage-local ASR/model initialization can take tens of seconds, so the
        # persistent endpoint must exist before the task thread reports ready.
        if self.gesture_factory:
            from GuideBot.actions.catalog import Catalog
            self._gesture_factory(self.directory, None, catalog=Catalog(),
                execution_mode='robot' if self.options.get('gesture_backend') == 'unitree'
                else 'simulation').start()
        self.thread = threading.Thread(target=self._run,name='competition-tasks',daemon=True)
        self.thread.start()

    def fail(self, error):
        self.errors.append(type(error).__name__ + ': ' + str(error))
        self.event('task.failed',error=self.errors[-1])
        self.stopping.set()

    def mark_speech(self, pressed_at=None):
        session = self.current
        return session.mark_speech(pressed_at) if session else dict(handled=True,status='inactive')

    def control(self, command, **fields):
        session = self.current
        if session is None or not hasattr(session,'control'):
            raise ValueError('当前阶段没有导览播放控制')
        if command not in {'wake','status','stop','pause','resume'}:
            raise ValueError('比赛流程不允许跳转讲解点')
        return session.control(command,**fields)

    def stop(self):
        self.stopping.set()
        if self.current:
            self.current.stopping.set()
            self.current._close_socket()
        if self.navigator:
            self.navigator.close()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=30)
        if self.shared_transport:
            self.shared_transport.close()
        return dict(completed=self.completed,errors=self.errors,service='competition')


class SharedGestureHandle:
    """Keep the ROS host endpoint alive across task stages and navigation."""
    def __init__(self, transport):
        self.transport = transport

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def start(self):
        if not self.transport.running:
            self.transport.start()

    def load_prepared(self, response_id, segment):
        self.transport.load_prepared(response_id, segment)

    def close(self):
        pass  # The competition owner closes the persistent transport once.
