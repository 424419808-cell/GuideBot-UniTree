"""Independent terminal entry for Task 4."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import signal

from GuideBot.conversation.m260c import audio_settings
from GuideBot.conversation.providers.qwen.protocol import settings
from .session import DemoSession

ROOT = Path(__file__).resolve().parent


def load_demo():
    config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
    if config['provider'] != 'qwen' or config['turn_mode'] not in ('server_vad', 'smart_turn_v2'):
        raise ValueError('Invalid Task 4 provider or turn mode')
    enable_search = config.get('enable_search', True)
    if type(enable_search) is not bool:
        raise ValueError('Task 4 enable_search must be boolean')
    if type(config['speech_rate']) not in (float, int) or not .5 <= config['speech_rate'] <= 2:
        raise ValueError('Task 4 speech_rate must be in 0.5..2')
    duplex_aec = config.get('duplex_aec', False)
    if duplex_aec is not True or config['wake_word_required'] is not True:
        raise ValueError('Task 4 playback interruption requires AEC and the double wake phrase')
    if (any(config[name] is not False for name in ('direct_voice_interrupt',
            'wait_prompt_enabled')) or config['continuous_microphone'] is not True):
        raise ValueError('Unsupported Task 4 configuration')
    instructions = (ROOT / 'prompt.md').read_text(encoding='utf-8').strip()
    narration = (ROOT / config['narration']).read_text(encoding='utf-8').strip()
    if not instructions or not narration:
        raise ValueError('Task 4 prompt and narration must be nonempty')
    qwen = settings()
    qwen.update(turn_mode=config['turn_mode'], speech_rate=config['speech_rate'],
                enable_search=enable_search, duplex_aec=duplex_aec,
                audio=audio_settings())
    qwen['audio'].update(wake_words=['小波小波'], wake_hotwords='小波 小波小波',
                         listen_wake=False, listen_denoise=True, listen_agc=True,
                         listen_processing_only=True)
    if duplex_aec:
        from GuideBot.conversation.processing.frontend import MODEL, installation
        model = installation() / 'models' / MODEL
        if not model.is_file():
            raise ValueError(f'Task 4 AEC model is missing: {model}')
    return qwen, instructions, narration


def main():
    parser = argparse.ArgumentParser(description='Task 4 小波语音问答')
    parser.add_argument('--check', action='store_true', help='Check local config and model paths')
    parser.add_argument('--diagnose-audio', action='store_true', help='Save local audio tracks')
    args = parser.parse_args()
    qwen, instructions, narration = load_demo()
    if args.check:
        print('Task 4 本地配置与模型路径检查通过。')
        return 0
    try:
        input('按 Enter 启动小波语音演示，Ctrl+C 停止。')
    except (KeyboardInterrupt, EOFError):
        return 130
    directory = ROOT.parents[2] / 'recordings' / 'task4' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    session = DemoSession(qwen['secret'], directory, qwen=qwen, instructions=instructions,
                          narration=narration, chunk_ms=200, diagnose_audio=args.diagnose_audio)
    previous = signal.signal(signal.SIGTERM, lambda *_: session.stopping.set())
    try:
        session.start()
        print(f'日志保存在 {directory}', flush=True)
        while not session.stopping.wait(.25):
            if not session.thread.is_alive():
                raise RuntimeError('Task 4 transport exited unexpectedly')
    except KeyboardInterrupt:
        pass
    finally:
        try:
            result = session.stop()
        finally:
            signal.signal(signal.SIGTERM, previous)
    return int(bool(result['errors']))


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, OSError, RuntimeError) as error:
        raise SystemExit(str(error))
