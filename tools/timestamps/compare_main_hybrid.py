"""Pinned main vs hybrid on saved PCM; final text upfront, not acoustic truth."""
import argparse
import importlib.util
import json
from pathlib import Path
import statistics
import subprocess
import sys
import wave
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from drivers.timestamps.runtime import ResponseAlignment, text_units, MODEL_PATH

def load_main(out):
    commit=subprocess.check_output(['git','rev-parse','origin/main'],text=True).strip()
    source=subprocess.check_output(['git','show',commit+':GuideBot/conversation/alignment/timestamps.py'])
    path=out/'main_timestamps.py';path.write_bytes(source)
    spec=importlib.util.spec_from_file_location('benchmark_main_timestamps',str(path))
    module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
    return commit,module

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,default=Path.home()/'.local/state/guidebot/ros2')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--max-replies',type=int,default=4)
    p.add_argument('--repeats',type=int,default=2)
    args=p.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    commit,mainmod=load_main(args.output)
    import torch
    backend=mainmod.MonotonicBackend(MODEL_PATH,threads=1,reuse_predictor=True,device='cuda:0')
    backend.warmup()
    report=dict(main_commit=commit,torch=torch.__version__,device=str(backend.device),
                final_text_upfront=True,acoustic_ground_truth=False,results=[],skipped=[])
    sources=[]
    for session in sorted(args.root.glob('*/session'),key=lambda p:p.stat().st_mtime,reverse=True):
        try:
            rows=[json.loads(l) for l in (session/'gesture.jsonl').read_text().splitlines()]
            texts={r['response_id']:r['text'] for r in rows if r['kind']=='gesture.text' and r.get('complete')}
            events=[json.loads(l) for l in (session/'events.jsonl').read_text().splitlines()]
            incomplete={e.get('response_id') for e in events if e.get('type')=='client.playback.stopped' and e.get('received_ms',0)>e.get('submitted_ms',0)+100}
            index=[json.loads(l) for l in (session/'audio-index.jsonl').read_text().splitlines()]
            with wave.open(str(session/'speaker-16k.wav'),'rb') as f:
                if (f.getframerate(),f.getnchannels(),f.getsampwidth())!=(16000,1,2):continue
                pcm=f.readframes(f.getnframes())
            for rid,text in texts.items():
                if rid in incomplete:
                    report['skipped'].append(dict(source=str(session),response_id=rid,reason='incomplete_recording'));continue
                audio=b''.join(pcm[e['sample_offset']*2:(e['sample_offset']+e['samples'])*2] for e in index if e['track']=='speaker' and e.get('response_id')==rid)
                if len(audio)<3*32000:continue
                if any(s[1]==text for s in sources):continue
                sources.append((rid,text,audio,str(session)))
                if len(sources)>=args.max_replies:break
            if len(sources)>=args.max_replies:break
        except (OSError,ValueError,KeyError):continue
    for n,(rid,text,audio,source) in enumerate(sources):
        for repeat in range(args.repeats):
            for policy in (['main','hybrid'] if (n+repeat)%2==0 else ['hybrid','main']):
                torch.manual_seed(1729)
                if policy=='main':state=mainmod.ResponseAlignment(rid,window=120,step=.5,tail=.1,resync_every=0,final_repair=False,punctuation_window=True)
                else:state=ResponseAlignment(rid,window=12,step=.5,tail=.1,resync_every=0,final_repair=False,hybrid_window=True,overlap=.3)
                state.set_text(text);records=[];ready=0.;first={};error=None
                try:
                    for offset in range(0,len(audio),16000):
                        state.data.extend(audio[offset:offset+16000]);r=state.update(backend);records.append(r)
                        ready=max(ready,len(state.data)/32000)+r['profile']['update_seconds']
                        for i,row in state.latest_starts.items():first.setdefault(i,ready-row['start'])
                    state.done=True;records.append(state.update(backend))
                except Exception as e:error=type(e).__name__+': '+str(e)
                times=sorted(r['profile']['update_seconds'] for r in records)
                result=dict(source=source,response_id=rid,duration_s=len(audio)/32000,units=len(text_units(text)),
                    policy=policy,repeat=repeat,error=error,coverage=len(state.latest_starts),
                    total_compute_s=sum(times),median_compute_s=statistics.median(times) if times else None,
                    p95_compute_s=times[min(len(times)-1,int(len(times)*.95))] if times else None,
                    max_compute_s=max(times,default=0),warnings=[r.get('reason') for r in records if r['kind']=='alignment.warning'],
                    revisions=sum(len(r.get('changes',[])) for r in records),
                    median_simulated_ready_lag_s=statistics.median(first.values()) if first else None,
                    max_window_s=max((r['profile'].get('window_seconds',0) for r in records),default=0))
                report['results'].append(result)
                (args.output/(rid+'-'+str(repeat)+'-'+policy+'.json')).write_text(json.dumps(records,ensure_ascii=False,indent=2))
                (args.output/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
                print(json.dumps(result,ensure_ascii=False),flush=True)
if __name__=='__main__':main()
