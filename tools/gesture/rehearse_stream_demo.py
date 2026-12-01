"""Replay verified stream-demo commands on G1 only after explicit Enter.

Default is read-only validation. --robot replays saved timings; it does not
re-run DeepSeek/GPU planning and makes no StepFun requests.
"""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from functools import partial
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from GuideBot.gesture.catalog import Catalog
from GuideBot.runtime.workers.motion import MotionRuntime
from GuideBot.runtime.workers.motion_executor import MotionExecutor
from GuideBot.runtime.environment import sdk_environment
from drivers.unitree_motion.paths import BUILD,server_arguments
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'examples/gesture_from_audio'))
from speaker_g1 import G1Speaker


def neutral_request(catalog,job,now):
    entry=catalog.assets['B_Neutral_Rest']['entry']
    return {'序列':dict(sequence_name=job.replace('-','_'),preserve_transition=True,
            steps=[dict(type=entry['type'],name='B_Neutral_Rest',transition_ms=2000,hold_ms=500)]),
            'end_monotonic':now+8,'job_id':job}


def load(result,catalog):
    summary=json.loads((result/'summary.json').read_text())
    provenance=json.loads((result/'provenance.json').read_text())
    commands=json.loads((result/'commands.json').read_text())
    native=json.loads((result/'native-execution.json').read_text())
    audio=result/'speech.wav'
    import wave
    with wave.open(str(audio),'rb') as f:
        if (f.getframerate(),f.getnchannels(),f.getsampwidth())!=(16000,1,2):raise ValueError('Requires mono16k PCM16')
        pcm=f.readframes(f.getnframes());duration=len(pcm)/32000
    if hashlib.sha256(pcm).hexdigest()!=provenance['sha256']:raise ValueError('Audio fingerprint changed')
    if not commands or len(commands)!=summary['completed_actions']:raise ValueError('Requires all saved commands to have completed')
    if abs(summary['audio_duration_s']-duration)>.001:raise ValueError('Audio duration mismatch')
    origin=provenance['playback_origin'];previous_end=0.;snapshot={}
    verified={r['job_id'] for r in native if r.get('success')}
    executor=MotionExecutor(catalog,mode='simulation',clock=lambda:1000.)
    for command in commands:
        if command['job_id'] not in verified:raise ValueError('Missing native completion')
        start=command['start_monotonic']-origin;end=command['end_monotonic']-origin
        if not 0<=previous_end<=start<end<=duration:raise ValueError('Commands overlap or exceed recorded audio')
        previous_end=end
        name=command['action']
        if name not in catalog.actions:raise ValueError('Action unavailable: '+name)
        asset=catalog.assets[name];meta=asset['metadata']
        snapshot[name]=dict(sha256=meta['sha256'],version=meta['version'],metadata_sha256=hashlib.sha256(json.dumps(meta,sort_keys=True).encode()).hexdigest())
        event=copy.deepcopy(command)
        for key in ('start_monotonic','arrival_monotonic','end_monotonic'):event[key]=1000.+command[key]-origin
        compiled=executor.sequence(event)
        if compiled['序列']!=command['sequence']['序列']:raise ValueError('Saved/current execution translation differs')
        checked=subprocess.run([str(BUILD/'motion_library_server'),'--check-sequence','-']+server_arguments(),input=json.dumps(compiled['序列']),text=True,capture_output=True)
        if checked.returncode:raise ValueError('Native precheck rejected '+name+': '+checked.stderr)
    # Preparation pose is also approved and fingerprinted.
    if 'B_Neutral_Rest' not in catalog.actions:raise ValueError('Approved neutral pose unavailable')
    neutral=catalog.assets['B_Neutral_Rest']['metadata']
    snapshot['B_Neutral_Rest']=dict(sha256=neutral['sha256'],version=neutral['version'],metadata_sha256=hashlib.sha256(json.dumps(neutral,sort_keys=True).encode()).hexdigest())
    for job in ('prepare-neutral','finish-neutral'):
        sequence=neutral_request(catalog,job,1000.)['序列']
        checked=subprocess.run([str(BUILD/'motion_library_server'),'--check-sequence','-']+server_arguments(),input=json.dumps(sequence),text=True,capture_output=True)
        if checked.returncode:raise ValueError('Native precheck rejected '+job+': '+checked.stderr)
    return summary,commands,audio,origin,snapshot


def run(result,catalog,checked,logdir,*,runtime_factory=MotionRuntime,speaker_factory=G1Speaker,clock=time.monotonic,sleep=time.sleep):
    summary,commands,audio_path,old_origin,snapshot=checked
    logdir.mkdir(parents=True,exist_ok=False)
    runtime=runtime_factory();runtime.log_directory=logdir
    if isinstance(runtime,MotionRuntime):runtime.popen=partial(runtime.popen,env=sdk_environment())
    speaker=None;events=[];executor=MotionExecutor(catalog,mode='robot',request=runtime.request,clock=clock)
    def emit(kind,**fields):
        event=dict(kind=kind,monotonic=clock(),**fields);events.append(event)
        with (logdir/'events.jsonl').open('a') as f:f.write(json.dumps(event,ensure_ascii=False)+'\n')
        print(json.dumps(event,ensure_ascii=False),flush=True)
    def wait_job(job,deadline,monitor_audio=False):
        while clock()<deadline:
            if monitor_audio and (speaker.error or speaker.poll() is not None):raise RuntimeError('Audio stopped during action')
            status=runtime._status();execution=status.get('execution') or {}
            if status.get('ownership')!='owned':raise RuntimeError('Upper-body ownership lost')
            if execution.get('job_id')==job:
                if execution['state']=='rejected':raise RuntimeError(execution.get('reason','Native execution rejected'))
                if execution['state']=='completed' and status['state']=='idle':return
            sleep(.01)
        raise TimeoutError('Native completion deadline exceeded: '+job)
    def neutral(job):
        now=clock()
        runtime.request(neutral_request(catalog,job,now))
        wait_job(job,now+8)
    try:
        # Detect file changes between read-only validation and the Enter press.
        current=load(result,Catalog())
        if current[4]!=snapshot or current[1]!=commands:raise ValueError('Assets or commands changed after validation')
        (logdir/'asset-snapshot.json').write_text(json.dumps(snapshot,ensure_ascii=False,indent=2))
        runtime.start();neutral('prepare-neutral');emit('initial_pose_ready')
        speaker=speaker_factory();origin=speaker.start(audio_path,logdir)
        emit('playback_started',origin=origin,duration_s=summary['audio_duration_s'],mode='saved_stream_command_replay',stepfun_called=False,deepseek_called=False)
        for i,old in enumerate(commands):
            event=copy.deepcopy(old)
            for key in ('start_monotonic','arrival_monotonic','end_monotonic'):event[key]=origin+old[key]-old_origin
            event['job_id']='stream-rehearsal-'+str(i)
            while clock()<event['start_monotonic']-.25:
                if speaker.error or speaker.poll() is not None:raise RuntimeError('Audio stopped before action')
                sleep(min(.02,max(0,event['start_monotonic']-.25-clock())))
            result_event=executor.handle('gesture.command',event)
            emit('gesture.command',action=event['action'],job_id=event['job_id'],start_s=event['start_monotonic']-origin,end_s=event['end_monotonic']-origin,result=result_event)
            wait_job(event['job_id'],event['end_monotonic']+.25,monitor_audio=True)
            emit('gesture.completed',action=event['action'],job_id=event['job_id'],elapsed_s=clock()-origin)
        while speaker.poll() is None:
            if speaker.error:raise RuntimeError(speaker.error)
            sleep(.02)
        if speaker.returncode:raise RuntimeError('Speaker process failed')
        neutral('finish-neutral');emit('finished',completed=len(commands))
    except BaseException as e:
        emit('stopping',reason=type(e).__name__,message=str(e));raise
    finally:
        try:
            if speaker:speaker.close()
        finally:
            runtime.stop();emit('session_closed')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--result',type=Path,default=Path.home()/'Desktop/GuideBot-stream-demo-20261201')
    p.add_argument('--robot',action='store_true');args=p.parse_args()
    catalog=Catalog();checked=load(args.result,catalog)
    print('只读验收通过：%.2f秒，%d条动作；音频指纹、资产、原生轨迹和串行窗口有效。'%(checked[0]['audio_duration_s'],len(checked[1])))
    print('本入口回放已验证的动作时序，不重新规划，不调用StepFun/DeepSeek。')
    if not args.robot:
        print('未初始化设备。添加--robot后，仍需手动按Enter开始。');return
    print('即将真实播放语音并驱动G1双臂。请站稳机器人、关闭其他双臂控制程序，并留出手臂运动空间。Ctrl+C停止。')
    answer=input('按Enter开始；输入其他内容取消：')
    if answer:return
    logdir=Path.home()/'.local/state/guidebot/experiments'/('stream-rehearsal-'+str(time.time_ns()))
    print('真机日志：'+str(logdir),flush=True)
    run(args.result,catalog,checked,logdir)
if __name__=='__main__':main()
