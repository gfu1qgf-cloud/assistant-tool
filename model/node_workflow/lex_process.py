"""Bounded duplex link to a trusted-code worker; host invokes only registered capabilities."""
import json
import os
from pathlib import Path
from queue import Queue, Empty, Full
import subprocess
import sys
from threading import Thread
from time import monotonic

from .code_node import MAX_WIRE, decode, encode, _kill
from .code_process import ProcessJob

MAX_CALLS = 128
_ENV = {'SYSTEMROOT','WINDIR','PATH','PATHEXT','COMSPEC','SYSTEMDRIVE','TEMP','TMP',
        'USERPROFILE','HOME','HOMEDRIVE','HOMEPATH','APPDATA','LOCALAPPDATA','LANG','LC_ALL','PYTHONUTF8'}


def execute(params, values, api, context):
    from .lex import dispatch
    from model.OfflineMode import is_offline
    command=([sys.executable,'--lex-worker'] if getattr(sys,'frozen',False) else
             [sys.executable,'-I','-B',str(Path(__file__).with_name('lex_worker.py'))])
    proc=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),
                          start_new_session=os.name!='nt',env={k:v for k,v in os.environ.items() if k.upper() in _ENV})
    job=None
    outgoing,incoming=Queue(2),Queue(2)
    workers=[]
    deadline=monotonic()+params.get('timeout',30)

    def check():
        context.check_canceled()
        if monotonic()>deadline: raise TimeoutError('LEX 运行超时，已停止脚本进程。')

    def tx():
        try:
            while (data:=outgoing.get()) is not None:
                proc.stdin.write(data); proc.stdin.flush()
        except OSError:
            return

    def rx():
        try:
            while True:
                line=proc.stdout.readline(MAX_WIRE+1)
                incoming.put(line,timeout=.8)
                if not line or len(line)>MAX_WIRE: return
        except (OSError,Full):
            return

    def send(value):
        raw=json.dumps(value,ensure_ascii=False,allow_nan=False).encode('utf-8')+b'\n'
        if len(raw)>MAX_WIRE: raise ValueError('LEX 通信数据超过16MB。')
        try: outgoing.put_nowait(raw)
        except Full as error: raise ValueError('LEX 脚本未接收能力调用响应。') from error

    try:
        job=ProcessJob(proc,params.get('memory',512))
        workers=[Thread(target=tx,daemon=True),Thread(target=rx,daemon=True)]
        for worker in workers: worker.start()
        trial=getattr(context,'lex_trial',False)
        send({'code':params['code'],'inputs':encode(values),'api':list(api),
              'offline':is_offline() or trial,'trial':trial})
        call_count=0
        while True:
            check()
            try: wire=incoming.get(timeout=.05)
            except Empty:
                if proc.poll() is not None and not workers[1].is_alive(): raise RuntimeError('LEX 脚本进程异常退出。')
                continue
            if not wire or len(wire)>MAX_WIRE: raise RuntimeError('LEX 脚本通信中断或数据过大。')
            reply=json.loads(wire)
            if not isinstance(reply,dict): raise ValueError('LEX 通信格式无效。')
            if 'call' in reply:
                call_count+=1
                if call_count>MAX_CALLS: raise ValueError(f'一次 LEX 最多调用 {MAX_CALLS} 次插件能力。')
                name=reply['call']
                if not isinstance(name,str) or name not in api:
                    raise ValueError('脚本请求了当前工作流未开放的能力。')
                try:
                    value=dispatch(api[name],decode(reply['args']),decode(reply['kwargs']),context)
                    value=encode(value)
                except Exception as error:
                    check()
                    send({'error':f'{name}：{error}'})
                else:
                    check()
                    send({'value':value})
                continue
            if reply.get('log'): context.report('LEX 输出：\n'+reply['log'],None)
            if 'error' in reply:
                line=reply.get('line')
                raise ValueError(f'LEX 第 {line} 行：{reply["error"]}' if line else 'LEX：'+reply['error'])
            if 'result' not in reply: raise ValueError('LEX 未返回结果。')
            return decode(reply['result'])
    finally:
        if job is not None: job.close()
        _kill(proc)
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)
        try: outgoing.put_nowait(None)
        except Full: pass
        for worker in workers: worker.join(1)
        proc.stdin.close(); proc.stdout.close()
