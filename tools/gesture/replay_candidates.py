"""Reevaluate recorded candidates at fixed arrival times; no model or audio I/O."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from GuideBot.gesture.catalog import Catalog
from GuideBot.gesture.scheduler import Scheduler
from GuideBot.runtime.workers.motion_executor import MotionExecutor

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--source',type=Path,required=True);p.add_argument('--output',type=Path,required=True);args=p.parse_args()
    args.output.mkdir(parents=True,exist_ok=False)
    source=args.source;provenance=json.loads((source/'provenance.json').read_text());origin=provenance['playback_origin']
    baseline=json.loads((source/'summary.json').read_text());g=[json.loads(l) for l in (source/'gesture.jsonl').read_text().splitlines()]
    alignment=json.loads((source/'alignment-events.json').read_text());items=[]
    for e in g:
        if e['kind'] in {'gesture.text','gesture.planned'}:items.append((e['monotonic']-origin,e['kind'],e))
    for e in alignment:
        if e['kind']=='alignment.starts':items.append((e['received_monotonic']-origin,'alignment',e))
    items.sort(key=lambda x:x[0]);now=[1000.+min(0.,items[0][0])];catalog=Catalog();events=[]
    executor=MotionExecutor(catalog,mode='simulation',clock=lambda:now[0])
    def emit(kind,**kw):
        row=dict(kind=kind,time_s=now[0]-1000,**kw)
        if kind=='gesture.command':
            try:row['execution']=executor.handle(kind,kw)
            except ValueError as error:row['execution_error']=str(error)
        events.append(row);return row
    s=Scheduler(catalog,emit,clock=lambda:now[0]);s.playback('r',1000.)
    cursor=0;stop=1000.+baseline['audio_duration_s']
    while now[0]<stop:
        while cursor<len(items) and items[cursor][0]<=now[0]-1000:
            _,kind,e=items[cursor];cursor+=1
            if kind=='gesture.text':s.text('r',e['text'])
            elif kind=='alignment':s.alignment('r',dict(version=e['version'],anchors=e['anchors']))
            else:
                row={k:e[k] for k in ('action','keyframes','hold_s')}
                plan=catalog.validate(row,range(len(s.replies['r'].units)),[])
                s.add('r',plan,s.replies['r'].units,e['request_id'])
        if s.active and now[0]>=s.active['busy_until']-.1:
            s.execution_result(s.active['job'].id,True,'virtual_completion_after_phase_duration')
        s.tick();now[0]+= .01
    commands=[e for e in events if e['kind']=='gesture.command' and not e.get('execution_error')]
    deferred={e['job_id'] for e in events if e['kind']=='gesture.deferred'}
    result=dict(fixed_candidate_arrivals=True,new_model_calls=0,hardware_started=False,
        baseline_native_completed=baseline['completed_actions'],new_virtual_commands=len(commands),
        recovered_deferred_commands=[e['job_id'] for e in commands if e['job_id'] in deferred],
        skipped=[e for e in events if e['kind']=='gesture.skipped'],
        commands=[dict(action=e['action'],start_s=e['start_monotonic']-1000,end_s=e['end_monotonic']-1000,job_id=e['job_id']) for e in commands],
        limitation='Virtual completion plus production sequence validation; native live completion tested separately.')
    (args.output/'events.json').write_text(json.dumps(events,ensure_ascii=False,indent=2))
    (args.output/'summary.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(result,ensure_ascii=False))
if __name__=='__main__':main()
