"""Queue a prerecorded prompt when the consultant response is slow."""
import uuid
import wave

from GuideBot.configuration import REPO
from GuideBot.conversation.processing.endpoint import SpeechEndpoint


class ConsultantWaitPrompt:
    def __init__(self, speaker, report, delay=3.0):
        self.speaker = speaker
        self.report = report
        self.delay = delay
        self.deadline = None
        self.item = None
        self.endpoint = None
        self.playback_id = None
        self.played = False
        self.vad = None
        try:
            self.vad = SpeechEndpoint()
        except (ImportError, OSError, ValueError, RuntimeError):
            self.report('qwen.wait_vad_unavailable', '本地语音检测不可用，等待提示按云端判停计时。')

    def accept_audio(self, pcm, now):
        if self.vad is None or self.played:
            return
        ended = self.vad.accept(pcm)
        if ended:
            segment = self.vad.vad.front
            trailing = max(0, self.vad.samples - segment.start - len(segment.samples)) / 16000
            self.deadline = getattr(pcm, 'capture_received_at', None) or now
            self.deadline += self.delay - trailing
            self.vad.reset()
        elif self.vad.started:
            self.deadline = None

    def observe(self, event, now):
        kind, item = event['type'], event.get('item_id')
        if kind == 'conversation.item.input_audio_transcription.started':
            self.endpoint = None
        elif kind == 'input_audio_buffer.speech_stopped' and event.get('reason') != 'turn_invalid':
            self.endpoint = (item, now)
        elif kind in {'input_audio_buffer.committed', 'qwen.invalid_turn_recovery_started'}:
            if item and item != self.item:
                self.item = item
                started = self.endpoint[1] if self.endpoint and self.endpoint[0] == item else now
                if self.deadline is None and not self.played:
                    self.deadline = started + self.delay
                self.endpoint = None
        elif kind == 'response.output_audio.delta' and event.get('delta'):
            self.deadline = None
        elif kind in {'response.output_audio.done', 'qwen.final_asr_retry_started'}:
            self.deadline = None
            self.played = False
            if self.vad is not None:
                self.vad.reset()

    def tick(self, now):
        if self.deadline is None or now < self.deadline:
            return
        self.played = True
        elapsed = now - self.deadline + self.delay
        self.deadline = None
        try:
            with wave.open(str(REPO/'assets/audio/consultant_wait/audio.wav'), 'rb') as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 16000):
                    raise wave.Error('Expected mono PCM16 at 16 kHz')
                pcm = audio.readframes(audio.getnframes())
                if not pcm or len(pcm) % 2:
                    raise wave.Error('Invalid PCM length')
        except (OSError, wave.Error, EOFError):
            self.report('qwen.wait_prompt_unavailable', '等待提示音频不可用。')
            return
        self.playback_id = 'consultant-wait-' + uuid.uuid4().hex
        self.speaker.feed_pcm16(self.playback_id, pcm)
        self.speaker.finish(self.playback_id)
        self.report('qwen.wait_prompt', '已排入联网搜索提示音频。',
                    elapsed_s=round(elapsed, 3), response_id=self.playback_id)

    def close(self):
        if self.playback_id in self.speaker.pending_response_ids():
            self.speaker.cancel(self.playback_id, 'consultant_wait_turn_ended')
