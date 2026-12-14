"""M260C processing policy, sample framing and stale-frame fences."""
import threading
from pathlib import Path

import numpy as np

from .denoise import DPDFNet
from .reference import PlaybackEcho
from .localvqe import installation

MODEL = 'localvqe-v1.4-aec-200K-f32.gguf'
SMALL_GAP_SAMPLES = 1024  # 64 ms / four capture packets at 16 kHz


class AudioFrame(bytes):
    def __new__(cls, pcm, mode, epoch, token, gap_samples=0):
        obj = super().__new__(cls, pcm)
        obj.mode, obj.epoch, obj.token = mode, epoch, token
        obj.gap_samples = gap_samples
        return obj


class Frontend:
    """Return 20 ms listening frames or wake audio; never send cloud events."""
    modes = {'off', 'wake', 'listen', 'tour_playback', 'duplex'}

    def __init__(self, options, *, tour, wake, trace=None, record=None,
                 denoiser=None, echo=None, listen_denoiser=None, gain=None, duplex_aec=False):
        self.options, self.tour, self.wake = options, tour, wake
        self.trace, self.record = trace, record
        self.denoise = denoiser if denoiser is not None else DPDFNet(Path(options['denoise_model']))
        self.listen_denoise = (listen_denoiser if listen_denoiser is not None else DPDFNet(Path(options['denoise_model']))) if options.get('listen_denoise', False) else None
        if self.listen_denoise is not None and listen_denoiser is None:
            self.listen_denoise.process(np.zeros(320, dtype='<i2'))
            self.listen_denoise.reset()
        self.agc = None
        if options.get('listen_agc', False):
            from .agc2 import AGC2
            self.agc = gain if gain is not None else AGC2()
        self.echo = (echo if echo is not None else PlaybackEcho(
            delay_ms=0, model=installation()/'models'/MODEL, threads=options.get('aec_threads', 1),
            on_event=trace)) if tour or duplex_aec else None
        self.duplex_aec = duplex_aec
        self.reference_token = None
        if self.echo is not None:
            self.echo.on_far = lambda pcm: self._record('aec-reference', pcm)
        self.state_lock = threading.Lock()
        self.mode, self.epoch = 'off', 0
        self.key = self.wake_key = None
        self.pending = bytearray()
        self.listen_input = bytearray()
        self.listen_wake_input = bytearray()
        self.closed = False
        self.stats = {'listen_samples': 0, 'wake_samples': 0, 'aec_samples': 0,
                      'gap_filled_samples': 0, 'gap_resets': 0}

    def _record(self, name, pcm):
        if pcm and self.record:
            self.record(name, pcm)

    def set_mode(self, mode):
        if mode not in self.modes or (mode == 'duplex' and not self.duplex_aec):
            raise ValueError('Unknown microphone mode: ' + str(mode))
        with self.state_lock:
            if mode != self.mode:
                self.mode = mode
                self.epoch += 1
            return self.epoch

    def snapshot(self):
        with self.state_lock:
            return self.mode, self.epoch

    def current(self, frame, token=None):
        mode, epoch = self.snapshot()
        return (not self.closed and frame.mode == mode and frame.epoch == epoch
                and (mode not in {'tour_playback', 'duplex'} or frame.token == token))

    def reset_capture(self):
        with self.state_lock:
            self.epoch += 1
        self.key = None
        self.pending.clear()
        self.listen_input.clear()
        self.listen_wake_input.clear()
        if self.listen_denoise is not None:self.listen_denoise.reset()

    def add_reference(self, pcm, submitted_at, **details):
        if not self.closed and self.echo is not None and details.get('code') == 0:
            if self.duplex_aec:
                token = details.get('generation'), details.get('response_id')
                if token != self.reference_token:
                    self.echo.reset_stage()
                    self.echo.begin_playback(token[1])
                    self.reference_token = token
                    with self.state_lock:
                        self.epoch += 1
            self.echo.add_reference(pcm, submitted_at, **details)

    def stop_playback(self, stopped_at):
        if not self.closed and self.echo is not None:
            self.echo.stop_reference(stopped_at)
            if self.duplex_aec and self.reference_token is not None:
                self.reference_token = None
                with self.state_lock:
                    self.epoch += 1
            if self.trace:
                self.trace('frontend.playback_stopped', stopped_at=stopped_at)

    def process(self, pcm, received_at, token=None, *, gap_samples=0):
        mode, epoch = self.snapshot()
        key = (mode, epoch, token if mode in {'tour_playback', 'duplex'} else None)
        if key != self.key:
            self.pending.clear()
            self.listen_input.clear()
            self.listen_wake_input.clear()
            self.denoise.reset()
            if self.echo is not None:
                if mode == 'tour_playback' and token is not None:
                    self.echo.discard_pending()
                    self.echo.begin_playback(token[1])
                elif mode == 'duplex':
                    self.echo.discard_pending()
                    if self.listen_denoise is not None:
                        self.listen_denoise.reset()
            self.key = key
            if self.trace:
                self.trace('frontend.mode', mode=mode, epoch=epoch, playback_token=token)
        raw = np.frombuffer(pcm, '<i2')
        prefix = []
        if gap_samples > 0:
            if gap_samples <= SMALL_GAP_SAMPLES:
                self.stats['gap_filled_samples'] += gap_samples
                # Insert exactly the missing input duration, advancing the
                # existing DSP/10ms framing state just like real silent PCM.
                prefix = self.process(bytes(gap_samples*2), received_at-len(pcm)/32000, token)
            else:
                self.stats['gap_resets'] += 1
                self.pending.clear()
                self.listen_input.clear()
                self.listen_wake_input.clear()
                self.denoise.reset()
                if self.listen_denoise is not None:self.listen_denoise.reset()
                if self.echo is not None:
                    self.echo.reset_timeline()
                if mode in {'wake', 'tour_playback'} or (mode == 'duplex' and token is not None) or (mode == 'listen' and self.options.get('listen_wake')):
                    # Ordered with audio in the transport queue. Do not bump the
                    # mode epoch: preceding complete ASR jobs remain eligible.
                    prefix = [AudioFrame(b'', mode, epoch, token, gap_samples)]
        if mode == 'off' or (mode == 'tour_playback' and token is None):
            return []
        if mode == 'tour_playback':
            result = self.echo.process(pcm, received_at)
            self.stats['aec_samples'] += len(result)//2
            self._record('microphone-aec', result)
        else:
            if mode == 'wake':
                clean = self.denoise.process(raw)
                result = clean.tobytes()
                self._record('microphone-denoise', result)
            else:
                if mode == 'duplex' and token is not None:
                    pcm = self.echo.process(pcm, received_at)
                    self.stats['aec_samples'] += len(pcm)//2
                    self._record('microphone-aec', pcm)
                result = pcm
                if self.options.get('listen_wake') and self.listen_denoise is None:
                    wake_pcm = (self.denoise.process(raw).tobytes()
                                if self.options.get('listen_wake_denoise', True) else pcm)
                    self.listen_wake_input.extend(wake_pcm)
                    self._record('wake-input', wake_pcm)
                if ((self.listen_denoise is not None or self.agc is not None)
                        and (mode == 'listen' or not self.options.get('listen_processing_only', False))):
                    # Fixed 20ms input framing matches the validated experiment,
                    # independent of M260C's 16ms capture packets.
                    self.listen_input.extend(pcm)
                    chunks=[]
                    while len(self.listen_input)>=640:
                        frame=bytes(self.listen_input[:640]);del self.listen_input[:640]
                        clean=(self.listen_denoise.process(np.frombuffer(frame,'<i2')).tobytes()
                               if self.listen_denoise is not None else frame)
                        if self.listen_denoise is not None:self._record('microphone-denoise',clean)
                        if self.options.get('listen_wake') and self.listen_denoise is not None:
                            self.listen_wake_input.extend(clean)
                            self._record('wake-input', clean)
                        if self.agc is not None:
                            clean=self.agc.process(clean)
                            self._record('microphone-agc',clean)
                        chunks.append(clean)
                    result=b''.join(chunks)
        frames = list(prefix)
        if mode in {'listen', 'duplex'}:
            self.pending.extend(result)
            while len(self.pending) >= 640:
                frame = AudioFrame(bytes(self.pending[:640]), mode, epoch, token if mode == 'duplex' else None)
                if self.options.get('listen_wake'):
                    frame.wake_pcm = bytes(self.listen_wake_input[:640])
                    del self.listen_wake_input[:640]
                frames.append(frame)
                del self.pending[:640]
            self.stats['listen_samples'] += sum(len(frame)//2 for frame in frames[len(prefix):])
        elif result:
            self._record('wake-input', result)
            self.stats['wake_samples'] += len(result)//2
            frames.append(AudioFrame(result, mode, epoch, token))
        return frames

    def detect(self, frame, token=None):
        wake_mode = frame.mode in {'wake', 'tour_playback'} or (frame.mode == 'duplex' and token is not None)
        if self.wake is None or not wake_mode or not self.current(frame, token):
            return False
        key = frame.mode, frame.epoch, frame.token
        if self.wake_key != key:
            self.wake.reset()
            self.wake_key = key
        if frame.gap_samples:
            self.wake.discontinuity(frame.gap_samples)
        if self.trace:
            position = getattr(self.wake, 'input_position', None)
            self.trace('wake.input',
                       capture_seq=getattr(frame, 'capture_seq', None),
                       capture_received_at=getattr(frame, 'capture_received_at', None),
                       asr_sample_offset=position() if callable(position) else None,
                       samples=len(frame)//2, playback_token=frame.token)
        if frame.mode == 'duplex':
            self._record('wake-input', frame)
        return self.wake.detect(frame)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.wake is not None:
            self.wake.close()
        if self.agc is not None:
            self.agc.close()
            self.stats["agc"] = dict(self.agc.stats)
        if self.echo is not None:
            self.echo.close()
            self.stats['aec'] = dict(self.echo.stats)
