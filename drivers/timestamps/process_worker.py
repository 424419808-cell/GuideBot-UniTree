"""JSON pipe transport for an isolated timestamp Python environment."""
import base64
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading


def encode_message(message):
    action,rid,payload,sent_at=message
    if action=='audio':payload=base64.b64encode(payload).decode('ascii')
    elif action=='bundle' and 'audio' in payload:
        payload=dict(payload,audio=base64.b64encode(payload['audio']).decode('ascii'))
    return json.dumps([action,rid,payload,sent_at],ensure_ascii=False)+'\n'


def decode_message(line):
    action,rid,payload,sent_at=json.loads(line)
    if action=='audio':payload=base64.b64decode(payload,validate=True)
    elif action=='bundle' and 'audio' in payload:
        payload=dict(payload,audio=base64.b64decode(payload['audio'],validate=True))
    return action,rid,payload,sent_at


class LocalQueue(queue.Queue):
    def cancel_join_thread(self):pass
    def close(self):pass


class WorkerProcess:
    def __init__(self,python,incoming,outgoing,model_path,log_path,options,backend):
        self.python,self.incoming,self.outgoing=python,incoming,outgoing
        self.config=dict(model_path=model_path,log_path=log_path,alignment_options=options,backend_options=backend)
        self.credit=threading.Event()
        self.child=None
        self.error_log=None

    def start(self):
        env=dict(os.environ)
        for name in ('PYTHONPATH','PYTHONHOME','LD_LIBRARY_PATH'):
            env.pop(name,None)
        env.update(PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1')
        self.error_log=open(str(self.config['log_path'])+'.stderr','a')
        self.child=subprocess.Popen([self.python,'-m','drivers.timestamps.process_worker'],
            cwd=str(Path(__file__).resolve().parents[2]),env=env,stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,stderr=self.error_log,text=True,bufsize=1)
        self.child.stdin.write(json.dumps(self.config)+'\n');self.child.stdin.flush()
        threading.Thread(target=self._write,daemon=True,name='timestamp-pipe-input').start()
        threading.Thread(target=self._read,daemon=True,name='timestamp-pipe-output').start()

    def _write(self):
        try:
            while self.is_alive():
                try:message=self.incoming.get(timeout=.2)
                except queue.Empty:continue
                self.credit.clear()
                self.child.stdin.write(encode_message(message));self.child.stdin.flush()
                # Keep the OS pipe from becoming a FIFO of stale snapshots.
                # The child acknowledges consumption, not inference completion.
                while self.is_alive() and not self.credit.wait(.2):
                    pass
                if message[0]=='stop':return
        except (OSError,ValueError):
            self.outgoing.put(dict(kind='alignment.error',message='Timestamp pipe input closed'))

    def _read(self):
        try:
            for line in self.child.stdout:
                event=json.loads(line)
                if event.get('_transport_ack'):
                    self.credit.set()
                else:
                    self.outgoing.put(event)
        except (OSError,ValueError):
            self.outgoing.put(dict(kind='alignment.error',message='Invalid timestamp worker output'))
        finally:
            self.outgoing.put(dict(kind='alignment.error',message='Timestamp worker output closed'))
            if self.error_log:self.error_log.close()

    def is_alive(self):return self.child is not None and self.child.poll() is None
    def join(self,timeout=None):
        if self.child:
            try:self.child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:return
            for stream in (self.child.stdin,self.child.stdout):
                if stream and not stream.closed:stream.close()
    def terminate(self):
        if self.is_alive():self.child.terminate()


def main():
    from .runtime import _worker
    config=json.loads(sys.stdin.readline())
    output=sys.stdout
    class Input(queue.Queue):
        def get(self,*args,**kwargs):
            message=super().get(*args,**kwargs)
            output.write('{"_transport_ack":true}\n');output.flush()
            return message
    incoming=Input(maxsize=1)
    class Output:
        def put(self,event):
            output.write(json.dumps(event,ensure_ascii=False)+'\n');output.flush()
    def read():
        try:
            for line in sys.stdin:incoming.put(decode_message(line))
        finally:incoming.put(('stop','',None,0))
    threading.Thread(target=read,daemon=True).start()
    _worker(incoming,Output(),**config)

if __name__=='__main__':main()
