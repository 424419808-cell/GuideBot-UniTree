"""Compare window policies on saved speaker PCM. No API, playback or robot I/O.

Final transcript is supplied up front: this measures alignment computation and
coverage, not a faithful replay of original text deltas or acoustic ground truth.
"""
import argparse
import json
from pathlib import Path
import statistics
import re
import sys
import time
import wave
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from drivers.timestamps.runtime import MonotonicBackend, ResponseAlignment, MODEL_PATH, text_units

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--device',default='cpu',choices=['cpu','auto','cuda:0'])
    parser.add_argument('--strip-punctuation',action='store_true',help='Synthetic no-punctuation stress case; same audio and text units')
    parser.add_argument('--window',type=float,default=12.)
    args=parser.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    events=[json.loads(l) for l in (args.session/'gesture.jsonl').read_text().splitlines()]
    texts={e['response_id']:e['text'] for e in events if e['kind']=='gesture.text' and e.get('complete')}
    session_events=[json.loads(l) for l in (args.session/'events.jsonl').read_text().splitlines()]
    incomplete={e.get('response_id') for e in session_events if e.get('type')=='client.playback.stopped' and e.get('received_ms',0)>e.get('submitted_ms',0)+100}
    index=[json.loads(l) for l in (args.session/'audio-index.jsonl').read_text().splitlines()]
    with wave.open(str(args.session/'speaker-16k.wav'),'rb') as f:
        if (f.getframerate(),f.getnchannels(),f.getsampwidth())!=(16000,1,2):raise ValueError('Requires mono16k PCM16')
        pcm=f.readframes(f.getnframes())
    backend=MonotonicBackend(MODEL_PATH,threads=1,reuse_predictor=True,device=args.device)
    # Warm model before comparing; policy order is alternated between replies.
    backend.align(bytes(16000),text_units('你好'))
    report=dict(source=str(args.session),device=backend.device,final_text_upfront=True,
                acoustic_ground_truth=False,strip_punctuation=args.strip_punctuation,skipped=[],responses=[])
    for n,(rid,text) in enumerate(texts.items()):
        if rid in incomplete:
            report['skipped'].append(dict(response_id=rid,reason='speaker_recording_incomplete'))
            continue
        if args.strip_punctuation:
            text=re.sub(r'[，。！？；：,.!?;:]', '', text)
        audio=b''.join(pcm[e['sample_offset']*2:(e['sample_offset']+e['samples'])*2] for e in index if e['track']=='speaker' and e.get('response_id')==rid)
        if not audio:continue
        modes={}
        for hybrid in ([False,True] if n%2==0 else [True,False]):
            state=ResponseAlignment(rid,window=args.window,step=.5,tail=.1,resync_every=0,
                cursor_from_starts=True,final_repair=False,hybrid_window=hybrid,overlap=.3)
            state.set_text(text);records=[];first={};simulated_ready=0.
            for offset in range(0,len(audio),16000):
                state.data.extend(audio[offset:offset+16000]);r=state.update(backend)
                compute=r['profile']['update_seconds'];available=len(state.data)/32000
                simulated_ready=max(simulated_ready,available)+compute
                for i,row in state.latest_starts.items():first.setdefault(i,dict(available=available,ready=simulated_ready,start=row['start']))
                records.append(r)
            state.done=True;records.append(state.update(backend))
            times=[r['profile']['update_seconds'] for r in records]
            lag=[v['ready']-v['start'] for v in first.values()]
            name='hybrid' if hybrid else 'sliding'
            modes[name]=dict(total_compute_s=sum(times),median_compute_s=statistics.median(times),
                max_compute_s=max(times),final_coverage=len(state.latest),expected_units=len(text_units(text)),
                final_start_coverage=len(state.latest_starts),warnings=[r.get('reason') for r in records if r['kind']=='alignment.warning'],
                revisions=sum(len(r.get('changes',[])) for r in records),
                median_simulated_start_ready_lag_s=statistics.median(lag) if lag else None,
                max_window_s=max(r['profile'].get('window_seconds',0) for r in records),
                final_rows=sorted(state.latest.values(),key=lambda r:r['index']))
            (args.output/(rid+'-'+name+'.json')).write_text(json.dumps(records,ensure_ascii=False,indent=2))
            print(rid,name,{k:v for k,v in modes[name].items() if k!='final_rows'},flush=True)
        report['responses'].append(dict(response_id=rid,duration_s=len(audio)/32000,modes=modes))
    (args.output/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
if __name__=='__main__':main()
