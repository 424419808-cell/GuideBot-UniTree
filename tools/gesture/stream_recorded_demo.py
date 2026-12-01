"""Replay recorded arrivals through live DeepSeek, GPU alignment and native offline Player.
No StepFun, audio devices, DDS initialization, or robot connection is used.
"""
import argparse
import base64
import csv
import hashlib
import html
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import wave
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from dotenv import dotenv_values
from GuideBot.gesture.catalog import Catalog,units_for
from GuideBot.gesture.planner import Planner,bind_quotes
from GuideBot.gesture.service import GestureService
from GuideBot.gesture.timing import ALIGNMENT_OPTIONS,BACKEND_OPTIONS
from GuideBot.runtime.workers.motion_executor import MotionExecutor
from drivers.timestamps.runtime import StreamingTimestamps
from drivers.unitree_motion.client import request
from drivers.unitree_motion.paths import BUILD,server_arguments


def load_recording(source,rid):
    events=[json.loads(l) for l in (source/'events.jsonl').read_text().splitlines()]
    events=[e for e in events if e.get('response_id')==rid]
    audio_events=[e for e in events if e['type']=='response.audio.delta']
    deltas=[e for e in events if e['type']=='response.audio_transcript.delta']
    if not audio_events or not deltas or any('delta' not in e for e in deltas):
        raise ValueError('Requires recorded audio sizes and actual text deltas')
    full=next(e['transcript'] for e in events if e['type']=='response.audio_transcript.done')
    if ''.join(e['delta'] for e in deltas)!=full:raise ValueError('Text delta mismatch')
    for e in events:
        if e['type']=='client.playback.stopped' and e.get('received_ms',0)>e.get('submitted_ms',0)+100:
            raise ValueError('Speaker recording is incomplete')
    with wave.open(str(source/'speaker-16k.wav'),'rb') as f:
        if (f.getnchannels(),f.getframerate(),f.getsampwidth())!=(1,16000,2):raise ValueError('Requires mono16k PCM16')
        pcm=f.readframes(f.getnframes())
    index=[json.loads(l) for l in (source/'audio-index.jsonl').read_text().splitlines()]
    audio=b''.join(pcm[e['sample_offset']*2:(e['sample_offset']+e['samples'])*2] for e in index if e['track']=='speaker' and e.get('response_id')==rid)
    expected=sum(e['audio_bytes'] for e in audio_events)*2/3
    if abs(len(audio)-expected)>8:raise ValueError('PCM duration does not match complete network stream')
    first=min(e['elapsed'] for e in audio_events+deltas)
    items=[];network=0;previous=0
    for e in audio_events:
        network+=e['audio_bytes'];end=round(network/3)*2
        items.append((e['elapsed']-first,'audio',audio[previous:end]));previous=end
    for e in deltas:items.append((e['elapsed']-first,'text_delta',e['delta']))
    for e in events:
        if e['type']=='response.audio_transcript.done':items.append((e['elapsed']-first,'text_done',None))
        elif e['type']=='response.audio.done':items.append((e['elapsed']-first,'audio_done',None))
    return audio,full,sorted(items,key=lambda x:x[0]),audio_events[0]['elapsed']-first


class OfflineExecutor(MotionExecutor):
    def __init__(self,catalog,socket_name,output):
        super().__init__(catalog,mode='simulation')
        self.socket_name=socket_name;self.output=output;self.service=None
        self.commands=[];self.results=[];self.threads=[];self.playback_end=None
        self.lock=threading.Lock()
    def handle(self,kind,event):
        value=super().handle(kind,event)
        if kind!='gesture.command' or event.get('scheduler_managed'):return value
        if self.playback_end and event['end_monotonic']>self.playback_end:
            raise ValueError('Action cannot finish before recorded audio end')
        job=self.service.scheduler.active['job']
        reply=self.service.scheduler.replies[event['response_id']]
        item=dict(event,plan=job.plan.as_dict(),timing=dict(job.timing),
                  anchors={str(f['unit']):dict(reply.anchors[f['unit']]) for f in job.plan.parameters['keyframes']},
                  request_id=job.request_id,sequence=value['sequence'])
        with self.lock:self.commands.append(item)
        thread=threading.Thread(target=self.execute,args=(item,),daemon=True)
        self.threads.append(thread);thread.start()
        return dict(value,native_backend='offline_Player',accepted=True)
    def execute(self,item):
        result=dict(job_id=item['job_id'],action=item['action'],success=False,samples=[])
        try:
            wait=item['start_monotonic']-time.monotonic()
            if wait>0:time.sleep(wait)
            result['submitted_monotonic']=time.monotonic()
            request(self.socket_name,item['sequence'])
            deadline=item['end_monotonic']+.5
            while time.monotonic()<deadline:
                status=request(self.socket_name,{'状态':True})['status']
                now=time.monotonic();execution=status.get('execution') or {}
                if execution.get('job_id')==item['job_id']:
                    result['samples'].append(dict(monotonic=now,state=execution['state'],q=status.get('commanded_arm')))
                    if execution['state']=='running':result.setdefault('started_monotonic',now)
                    elif execution['state'] in {'completed','rejected'}:
                        result.update(success=execution['state']=='completed',finished_monotonic=now,native_execution=execution)
                        break
                time.sleep(.01)
            if not result['success']:result['error']=result.get('native_execution',{}).get('reason','native_completion_timeout')
        except Exception as e:result['error']=str(e)
        with self.lock:self.results.append(result)
        self.service.submit('execution_result',job_id=item['job_id'],success=result['success'],reason='native_offline_completed' if result['success'] else result.get('error','native_failed'))


def dump(path,value):path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')

def write_wav(path,pcm):
    with wave.open(str(path),'wb') as f:f.setparams((1,2,16000,0,'NONE','not compressed'));f.writeframes(pcm)


def make_report(out,audio,text,origin,executor,alignment,events):
    import numpy as np
    units=units_for(text);final=next((e for e in reversed(alignment) if e['kind']=='alignment.final'),{})
    timestamps=final.get('timestamps',[]);final_by_id={r['index']:r for r in timestamps}
    native={r['job_id']:r for r in executor.results};rows=[]
    for command in executor.commands:
        item=native.get(command['job_id'],{});asset=executor.catalog.assets[command['action']]
        weights=asset['metadata'].get('timing_profile',{}).get('frame_weights')
        if weights:
            fractions=[0.]
            for w in weights:fractions.append(fractions[-1]+w/sum(weights))
        else:
            times=asset['metadata'].get('keyframe_times_ms')
            if not times:
                times=[0.]
                for duration,_ in asset['points'][1:]:times.append(times[-1]+duration)
            fractions=[(t-times[0])/(times[-1]-times[0]) if times[-1]>times[0] else 0. for t in times]
        quotes={}
        request_dir=out/'planner-requests'/('%06d'%command['request_id'])
        try:
            raw=json.loads((request_dir/'raw-response.txt').read_text());payload=json.loads((request_dir/'input.json').read_text())['payload']
            for r in raw['actions']:
                bound=bind_quotes(r,payload['text'])
                if r['action']==command['action'] and bound['keyframes']==command['plan']['keyframes']:
                    quotes={f['frame']:f.get('quote',{}).get('text') for f in r['keyframes']};break
        except (ValueError,OSError,KeyError):pass
        keyframes=[]
        for f in command['plan']['keyframes']:
            target=command['anchors'][str(f['unit'])]['start']
            frame_at=command['arrival_monotonic']+fractions[f['frame']]*command['core_s']-origin
            target_q=asset['points'][f['frame']][1]
            matches=[(max(abs(a-b) for a,b in zip(sample['q'],target_q)),sample['monotonic']-origin)
                for sample in item.get('samples',[]) if sample.get('q')
                and abs(sample['monotonic']-origin-frame_at)<.25]
            nearest=min(matches,default=(float('inf'),None))
            observed=nearest[1] if nearest[0] <= .02 else None
            keyframes.append(dict(frame=f['frame'],unit=f['unit'],quote=quotes.get(f['frame']) or units[f['unit']]['text'],
                target_s=target,final_target_s=final_by_id.get(f['unit'],{}).get('start'),frame_s=frame_at,error_ms=(frame_at-target)*1000,observed_frame_s=observed,observed_frame_residual_rad=nearest[0] if nearest[1] is not None else None,
                observed_error_ms=(observed-target)*1000 if observed is not None else None))
        rows.append(dict(job_id=command['job_id'],action=command['action'],description=executor.catalog.actions[command['action']]['description'],
            start_s=command['start_monotonic']-origin,core_start_s=command['arrival_monotonic']-origin,
            end_s=command['end_monotonic']-.1-origin,deadline_s=command['end_monotonic']-origin,
            original_end_s=command['timing'].get('original_end_s',command['timing']['end_s']),
            compressed=command['timing'].get('compressed',False),core_s=command['core_s'],hold_s=command['hold_s'],
            success=item.get('success',False),native_finished_s=item.get('finished_monotonic',origin)-origin,
            native_error=item.get('error'),keyframes=keyframes))
    summary=dict(stepfun_called=False,deepseek_called=True,hardware_started=False,audio_device_opened=False,
        actual_recorded_text_deltas=True,actual_recorded_audio_arrivals=True,original_startup_buffer_removed=True,
        audio_duration_s=len(audio)/32000,text=text,alignment_device=next((e.get('device') for e in alignment if e['kind']=='alignment.ready'),None),
        alignment_units=len(timestamps),expected_units=len(units),
        completed_actions=sum(r['success'] for r in rows),commands=len(rows),actions=rows,
        deferred=[e for e in events if e['kind']=='gesture.deferred'],
        skipped=[e for e in events if e['kind']=='gesture.skipped'],
        cancelled=[e for e in events if e['kind']=='gesture.cancelled'],
        planner_results=[e for e in events if e['kind']=='gesture.planner_result'],
        errors=[e for e in events if e['kind']=='gesture.error' or e.get('execution_error')],
        limitation='Native offline Player completion validates software execution only; no physical motion or acoustic ground truth.')
    dump(out/'commands.json',executor.commands);dump(out/'summary.json',summary);dump(out/'timestamps.json',timestamps);dump(out/'native-execution.json',executor.results)
    write_wav(out/'speech.wav',audio)
    marked=np.frombuffer(audio,dtype='<i2').astype(np.float64)
    for r in rows:
        if not r['success']:continue
        for at,hz in [(r['start_s'],500)]+[(f['frame_s'],1000) for f in r['keyframes']]+[(r['end_s'],700)]:
            begin=round(at*16000);n=960;left=max(begin,0);right=min(len(marked),begin+n)
            if right>left:
                t=np.arange(n)/16000;tone=2500*np.sin(2*np.pi*hz*t)*np.sin(np.pi*np.arange(n)/n)**2
                marked[left:right]+=tone[left-begin:right-begin]
    write_wav(out/'speech-marked.wav',np.clip(marked,-32768,32767).astype('<i2').tobytes())
    with (out/'alignment.csv').open('w') as f:
        writer=csv.writer(f);writer.writerow(['action','success','start_s','end_s','frame','quote','target_s','frame_s','error_ms','native_observed_s','native_observed_error_ms'])
        for r in rows:
            for k in r['keyframes']:writer.writerow([r['action'],r['success'],r['start_s'],r['end_s'],k['frame'],k['quote'],k['target_s'],k['frame_s'],k['error_ms'],k['observed_frame_s'],k['observed_error_ms']])
    data=dict(summary=summary,timestamps=timestamps,native=executor.results)
    encoded=json.dumps(data,ensure_ascii=False).replace('<','\\u003c')
    wav=base64.b64encode((out/'speech.wav').read_bytes()).decode();markedwav=base64.b64encode((out/'speech-marked.wav').read_bytes()).decode()
    page='''<!doctype html><html lang="zh"><meta charset="utf-8"><title>实时流式动作回放</title><style>
body{font:16px system-ui;background:#101826;color:#e5edf6;max-width:1100px;margin:30px auto;padding:0 20px}audio{width:100%}button{padding:7px;margin:4px}#words span{display:inline-block;padding:3px;border-radius:4px;cursor:pointer}.on{background:#225fc8}.action{position:relative;background:#1e2b40;margin:12px 0;padding:10px;border-radius:8px}.active{outline:2px solid #38d9a9}.bar{height:10px;background:#26364e;position:relative;margin:9px 0}.segment{position:absolute;background:#38d9a9;height:100%}.point{position:absolute;background:#ffd43b;width:3px;height:16px;top:-3px}table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:7px;border-bottom:1px solid #33445b;text-align:left}.muted{color:#a6b5c9}pre{white-space:pre-wrap}#words{line-height:2;font-size:20px}</style>
<h1>语音与动作实时流式回放</h1><p>历史真实文本增量与音频到达节奏；重新调用DeepSeek、GPU时间戳和原生离线Player。无StepFun调用、无扬声器播放、无机器人连接。</p>
<p id="stats"></p><audio id="audio" controls src="data:audio/wav;base64,WAV"></audio><p><button id="plain">原始语音</button><button id="marked">标记版：低音=启动，高音=关键帧，中音=结束</button><span id="clock"></span></p>
<h2>逐字时间戳（点击跳转）</h2><div id="words"></div><h2>动作窗口与关键帧</h2><div id="actions"></div><h2>精确对齐表</h2><table><thead><tr><th>动作/原生完成</th><th>窗口</th><th>引用</th><th>关键词</th><th>计划关键帧</th><th>原生到位</th><th>原生偏差</th></tr></thead><tbody id="table"></tbody></table>
<h2>候选暂存、跳过、取消与错误</h2><p>暂存表示未入选当前计划，之后仍可自动入选；只有到期或失效才终止候选。</p><pre id="failures"></pre><p class="muted">绿色为动作完整窗口，黄色为关键帧。原生到位由离线Player关节角采样估计（约10ms轮询，取最接近目标姿态且最大关节误差≤0.02rad的采样），不是把计划时间当成实测；裁剪后允许偏差。原生完成是软件离线执行结果，不等同真机验收。当前高亮文字使用最终GPU时间戳，不是人工声学真值。</p>
<script>const D=DATA;const a=document.querySelector('#audio'),S=D.summary;const E=(tag,text)=>{let e=document.createElement(tag);e.textContent=text;return e};const fmt=x=>x.toFixed(3);
document.querySelector('#stats').textContent=`${S.audio_duration_s.toFixed(2)}秒 · GPU ${S.alignment_device} · 对齐${S.alignment_units}/${S.expected_units} · 原生完成${S.completed_actions}/${S.commands}`;
const words=[];D.timestamps.forEach(t=>{let e=E('span',t.text);e.onclick=()=>{a.currentTime=t.start};document.querySelector('#words').append(e);words.push([e,t])});
const blocks=[];S.actions.forEach(r=>{let box=E('div','');box.className='action';box.append(E('b',`${r.action} · ${r.success?'原生执行完成':'未完成'} · ${fmt(r.start_s)}～${fmt(r.end_s)}秒${r.compressed?' · 已裁剪':''}`));box.append(E('p',r.description));let bar=E('div','');bar.className='bar';let part=E('div','');part.className='segment';part.style.left=(100*r.start_s/S.audio_duration_s)+'%';part.style.width=(100*(r.end_s-r.start_s)/S.audio_duration_s)+'%';bar.append(part);r.keyframes.forEach(k=>{let p=E('span','');p.className='point';p.style.left=(100*k.frame_s/S.audio_duration_s)+'%';bar.append(p);let tr=E('tr','');[r.action+' / '+r.success,fmt(r.start_s)+'～'+fmt(r.end_s),k.quote,fmt(k.target_s)+'s',fmt(k.frame_s)+'s',k.observed_frame_s===null?'未测得':fmt(k.observed_frame_s)+'s',k.observed_error_ms===null?'—':k.observed_error_ms.toFixed(1)+'ms'].forEach(v=>tr.append(E('td',v)));document.querySelector('#table').append(tr)});box.append(bar);box.onclick=()=>{a.currentTime=Math.max(0,r.start_s-.3)};document.querySelector('#actions').append(box);blocks.push([box,r])});
a.ontimeupdate=()=>{document.querySelector('#clock').textContent=fmt(a.currentTime)+'秒';words.forEach(([e,t])=>e.classList.toggle('on',a.currentTime>=t.start&&a.currentTime<t.end));blocks.forEach(([e,r])=>e.classList.toggle('active',a.currentTime>=r.start_s&&a.currentTime<r.end_s))};
document.querySelector('#failures').textContent=JSON.stringify({deferred:S.deferred||[],skipped:S.skipped,cancelled:S.cancelled,errors:S.errors},null,2);function change(src){let t=a.currentTime;a.src=src;a.currentTime=t}document.querySelector('#plain').onclick=()=>change('data:audio/wav;base64,WAV');document.querySelector('#marked').onclick=()=>change('data:audio/wav;base64,MARKED');</script></html>'''
    page=page.replace('DATA',encoded).replace('WAV',wav).replace('MARKED',markedwav)
    (out/'index.html').write_text(page)
    print(json.dumps({k:summary[k] for k in ['completed_actions','commands','alignment_units','expected_units']},ensure_ascii=False))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source',type=Path,required=True);p.add_argument('--response-id',required=True)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--live-planner',action='store_true',required=True)
    args=p.parse_args();out=args.output;out.mkdir(parents=True,exist_ok=False)
    audio,text,items,play_offset=load_recording(args.source,args.response_id)
    config=dotenv_values(Path(os.environ.get('GUIDEBOT_CONFIG_FILE',Path.home()/'.config/guidebot/conversation.env')),interpolate=False)
    settings={k:os.environ.get(k) or config.get(k) for k in ('DEEPSEEK_API_KEY','DEEPSEEK_MODEL','DEEPSEEK_BASE_URL')}
    catalog=Catalog();planner=Planner(catalog,api_key=settings['DEEPSEEK_API_KEY'],model=settings['DEEPSEEK_MODEL'],base_url=settings['DEEPSEEK_BASE_URL'])
    if not planner.api_key:raise ValueError('DeepSeek key is not configured')
    socket_label='guidebot_stream_offline_'+str(os.getpid());socket_name='\0'+socket_label
    native_log=(out/'native-player.log').open('w')
    process=subprocess.Popen([str(BUILD/'motion_library_server'),'--offline-server','--socket-name',socket_label]+server_arguments(),stdout=native_log,stderr=subprocess.STDOUT)
    executor=OfflineExecutor(catalog,socket_name,out);alignment=[];events=[]
    service=GestureService(out,catalog=catalog,planner=planner,executor=executor,execution_mode='simulation',on_event=lambda kind,**kw:events.append(dict(kind=kind,monotonic=time.monotonic(),**kw)))
    executor.service=service
    def align_event(**e):
        alignment.append(dict(e,received_monotonic=time.monotonic()))
        if e['kind']=='alignment.starts':service.submit('alignment','r',version=e['version'],anchors=e['anchors'])
    worker=StreamingTimestamps(out,align_event,alignment_options=ALIGNMENT_OPTIONS,backend_options=BACKEND_OPTIONS)
    try:
        deadline=time.monotonic()+5
        while True:
            try:request(socket_name,{'状态':True});break
            except OSError:
                if time.monotonic()>deadline:raise
                time.sleep(.02)
        request(socket_name,{'接管':True})
        deadline=time.monotonic()+5
        while request(socket_name,{'状态':True})['status']['ownership']!='owned':
            if time.monotonic()>deadline:raise RuntimeError('Offline Player acquisition timed out')
            time.sleep(.01)
        worker.start(timeout=90);service.start();clock=time.monotonic();origin=clock+play_offset
        duration=len(audio)/32000;cursor=0;started=False
        dump(out/'provenance.json',dict(source=str(args.source),response_id=args.response_id,sha256=hashlib.sha256(audio).hexdigest(),
            text_deltas=sum(t=='text_delta' for _,t,_ in items),audio_packets=sum(t=='audio' for _,t,_ in items),
            playback_origin=origin,startup_buffer_s=0,recorded_audio_arrival_span_s=max(t for t,k,_ in items if k=='audio')-play_offset))
        while time.monotonic()<origin+duration+.15:
            elapsed=time.monotonic()-clock
            if not started and time.monotonic()>=origin:
                service.submit('playback','r',origin=origin);started=True
            while cursor<len(items) and items[cursor][0]<=elapsed:
                _,kind,value=items[cursor];cursor+=1
                if kind=='text_delta':service.submit('text_delta','r',text=value);worker.send('text_delta','r',value)
                elif kind=='audio':worker.send('audio','r',value)
                elif kind=='text_done':service.submit('done','r')
                elif kind=='audio_done':worker.send('done','r');executor.playback_end=origin+duration
            time.sleep(.005)
        service.submit('cancel','r',reason='simulated_playback_ended');time.sleep(.1)
        for thread in executor.threads:thread.join(timeout=2)
    finally:
        worker.close();service.close(wait=True)
        if process.poll() is None:process.terminate()
        process.wait(timeout=5);native_log.close()
    dump(out/'alignment-events.json',alignment);dump(out/'gesture-events.json',events)
    make_report(out,audio,text,origin,executor,alignment,events)

if __name__=='__main__':main()
