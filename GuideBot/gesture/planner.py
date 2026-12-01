"""DeepSeek JSON/SSE client; secrets and provider error bodies never enter logs."""
import json
import os
import threading
import time

import requests

from .catalog import messages, strict_json


def bind_quotes(row, text):
    """Bind exact source references before validating eligible unit IDs."""
    from .catalog import units_for
    if 'keyframes' not in row:
        return row
    units = units_for(text)
    offsets = {u['text_offset']: u['unit_id'] for u in units}
    frames = []
    for item in row['keyframes']:
        if 'quote' not in item:  # Explicit legacy/offline fixture compatibility.
            frames.append(item)
            continue
        if set(item) != {'frame', 'quote'}:
            raise ValueError('Invalid quote keyframe')
        ref = item['quote']
        if (not isinstance(ref, dict) or set(ref) != {'text', 'occurrence'}
                or not isinstance(ref['text'], str) or not ref['text']
                or type(ref['occurrence']) is not int or ref['occurrence'] < 1):
            raise ValueError('Invalid exact quote')
        matches = [i for i in range(len(text)) if text.startswith(ref['text'], i)]
        if len(matches) < ref['occurrence']:
            raise ValueError('quote_not_found')
        offset = matches[ref['occurrence']-1]
        end = offset+len(ref['text'])
        if offset not in offsets or any(u['text_offset'] < end < u['text_offset']+len(u['text']) for u in units):
            raise ValueError('quote_not_unit_boundary')
        frames.append(dict(frame=item['frame'], unit=offsets[offset]))
    return dict(row, keyframes=frames)


class ActionStream:
    """Decode complete action objects without guessing string/brace boundaries."""
    def __init__(self, max_actions=3):
        self.max_actions = max_actions
        self.text = ''
        self.cursor = None
        self.rows = []
        self.decoder = json.JSONDecoder()

    def feed(self, fragment):
        self.text += fragment
        if len(self.text) > 32768:
            raise ValueError('Planner output limit exceeded')
        if self.cursor is None:
            pos = len(self.text) - len(self.text.lstrip())
            if pos >= len(self.text):
                return []
            if self.text[pos] != '{':
                raise ValueError('Expected JSON object')
            pos += 1
            pos += len(self.text[pos:]) - len(self.text[pos:].lstrip())
            try:
                key, pos = self.decoder.raw_decode(self.text, pos)
            except json.JSONDecodeError:
                return []
            if key != 'actions':
                raise ValueError('Expected actions as first JSON field')
            for token in (':', '['):
                pos += len(self.text[pos:]) - len(self.text[pos:].lstrip())
                if pos >= len(self.text):
                    return []
                if self.text[pos] != token:
                    raise ValueError('Invalid actions envelope')
                pos += 1
            self.cursor = pos
        result = []
        while True:
            pos = self.cursor
            pos += len(self.text[pos:]) - len(self.text[pos:].lstrip())
            if self.rows:
                if pos >= len(self.text) or self.text[pos] == ']':
                    break
                if self.text[pos] != ',':
                    raise ValueError('Expected action separator')
                pos += 1
                pos += len(self.text[pos:]) - len(self.text[pos:].lstrip())
            if pos >= len(self.text) or self.text[pos] == ']':
                break
            try:
                row, end = self.decoder.raw_decode(self.text, pos)
            except json.JSONDecodeError:
                break
            if not isinstance(row, dict) or (self.max_actions is not None and len(self.rows) >= self.max_actions):
                raise ValueError('Invalid action list or too many actions')
            # Re-decode with duplicate-key and nonfinite-number checks.
            row = strict_json(self.text[pos:end])
            result.append(row)
            self.rows.append(row)
            self.cursor = end
        return result

    def finish(self):
        root = strict_json(self.text)
        if not isinstance(root, dict) or set(root) != {'actions'} or root['actions'] != self.rows:
            raise ValueError('Invalid final action JSON')


class Planner:
    def __init__(self, catalog, *, api_key=None, model=None, base_url=None, timeout=20,
                 examples_path=None, session=None, trace=None):
        self.catalog = catalog
        self.api_key = api_key if api_key is not None else os.environ.get('DEEPSEEK_API_KEY', '')
        self.model = model or os.environ.get('DEEPSEEK_MODEL', 'deepseek-chat')
        self.base_url = (base_url or os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')).rstrip('/')
        self.timeout = timeout
        self.examples_path = examples_path
        self.session = session or requests
        self.trace = trace

    def plan(self, payload, on_action, cancelled=None):
        if not self.api_key:
            raise RuntimeError('DEEPSEEK_API_KEY is not set')
        cancelled = cancelled or threading.Event()
        if cancelled.is_set():
            return {'cancelled': True}
        prompt = messages(self.catalog, payload, **(
            {'examples_path': self.examples_path} if self.examples_path else {}))
        if self.trace:
            self.trace("messages", prompt)
        started = time.monotonic()
        stats = dict(model=self.model, first_content_seconds=None, first_action_seconds=None,
                     valid_actions=0, invalid_actions=0, invalid_reasons=[])
        whole_text = payload.get("planning_mode") == "whole_text_preplan"
        stream = ActionStream(max_actions=None if whole_text else 3)
        finished = False
        try:
            with self.session.post(self.base_url + '/chat/completions',
                                   headers={'Authorization': 'Bearer ' + self.api_key},
                                   json=dict(model=self.model, messages=prompt, stream=True,
                                             response_format={'type': 'json_object'}, stream_options={'include_usage':True},
                                             temperature=0, max_tokens=6000 if whole_text else 1200),
                                   timeout=(5, self.timeout), stream=True) as response:
                if response.status_code != 200:
                    raise RuntimeError(f'DeepSeek HTTP {response.status_code}')
                response.encoding = 'utf-8'
                for line in response.iter_lines(chunk_size=1, decode_unicode=True):
                    if cancelled.is_set():
                        return {**stats, 'cancelled': True}
                    if time.monotonic() - started > self.timeout * 2:
                        raise RuntimeError('DeepSeek total request deadline exceeded')
                    if not line or not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if data == '[DONE]':
                        break
                    packet = json.loads(data)
                    if isinstance(packet.get('usage'),dict):
                        stats['usage']=packet['usage']
                    if isinstance(packet.get('model'),str):
                        stats['response_model']=packet['model']
                    if 'error' in packet:
                        raise RuntimeError('DeepSeek stream error')
                    for choice in packet.get('choices', []):
                        reason = choice.get('finish_reason')
                        if reason is not None:
                            if reason != 'stop':
                                raise RuntimeError('DeepSeek output did not finish normally')
                            finished = True
                        content = choice.get('delta', {}).get('content') or ''
                        if content and self.trace:
                            self.trace('content', content)
                        if content and stats['first_content_seconds'] is None:
                            stats['first_content_seconds'] = time.monotonic() - started
                        for row in stream.feed(content):
                            try:
                                row = bind_quotes(row, payload.get('text', ''))
                                if any(f['unit'] not in payload['eligible_anchor_ids']
                                       for f in row.get('keyframes', [])):
                                    raise ValueError('quote_outside_eligible_window')
                                for frame in row.get('keyframes',[]):
                                    allowed=payload.get('eligible_frame_choices',{}).get(str(frame['unit']))
                                    if allowed is not None and frame['frame'] not in allowed.get(row['action'],[]):
                                        raise ValueError('insufficient_planning_lead_for_frame')
                                plan = self.catalog.validate(row, payload['eligible_anchor_ids'], payload['targets'],
                                                             payload.get('interaction_context'))
                                if payload.get('timing_contract') == 'semantic_keyframes' and 'keyframes' not in plan.parameters:
                                    raise ValueError('Semantic keyframes required')
                                if payload.get('timing_contract') == 'fixed_deadline' and plan.end_s is None:
                                    raise ValueError('Fixed playback start_s/end_s required')
                            except ValueError as error:
                                stats['invalid_actions'] += 1
                                stats['invalid_reasons'].append(str(error))
                                continue
                            if cancelled.is_set():
                                return {**stats, 'cancelled': True}
                            if stats['first_action_seconds'] is None:
                                stats['first_action_seconds'] = time.monotonic() - started
                            stats['valid_actions'] += 1
                            on_action(plan)
            if not finished:
                raise RuntimeError('DeepSeek stream ended before normal completion')
            stream.finish()
        except requests.RequestException:
            raise RuntimeError('DeepSeek network failure') from None
        stats['total_seconds'] = time.monotonic() - started
        return stats
