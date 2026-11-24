"""Trusted local Python runtime. This process is not a security sandbox."""
import contextlib
import json
import os
from pathlib import Path
import sys
import traceback
from types import SimpleNamespace

if __package__ in {None, ''}:
    sys.path.insert(0,str(Path(__file__).resolve().parents[2]))


def read_only_trial(event, args):
    # Guard ordinary Python filesystem/process APIs during a trusted script trial.
    # This is a mistake guard, not a sandbox for hostile code or native extensions.
    writes=(event=='open' and len(args)>2 and isinstance(args[2],int)
            and args[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND))
    if writes or event in {'os.remove','os.rename','os.mkdir','os.rmdir','os.link','os.symlink','os.chmod',
                           'os.chown','os.utime','os.truncate','os.chdir','os.system','os.exec','os.spawn',
                           'os.startfile','os.startfile/2','os.posix_spawn','subprocess.Popen','mmap.__new__',
                           'winreg.SetValue','winreg.CreateKey','winreg.DeleteKey','winreg.DeleteValue',
                           'winreg.LoadKey','winreg.SaveKey'} or event.startswith('ctypes.'):
        raise PermissionError('LEX 试跑是只读的：不允许写文件、修改系统或启动外部程序。')


def main():
    from model.node_workflow.code_node import decode, encode, public_classes, MAX_WIRE
    from model.node_workflow.code_stdio import binary_channel
    from model.node_workflow.code_worker import BoundedLog
    reader, own_reader=binary_channel('stdin')
    writer, own_writer=binary_channel('stdout')
    log=BoundedLog()

    def receive():
        data=reader.readline(MAX_WIRE+1)
        if not data or len(data)>MAX_WIRE or not data.endswith(b'\n'):
            raise ValueError('LEX 输入通信中断或超过上限。')
        return json.loads(data)

    def send(value):
        wire=json.dumps(value,ensure_ascii=False,allow_nan=False).encode('utf-8')+b'\n'
        if len(wire)>MAX_WIRE: raise ValueError('LEX 通信数据过大。')
        writer.write(wire); writer.flush()

    def method(name):
        def call(*args,**kwargs):
            frame=sys._getframe(1)
            send({'call':name,'args':encode(list(args)),'kwargs':encode(kwargs),
                  'line':frame.f_lineno if frame.f_code.co_filename=='<LEX>' else None})
            reply=receive()
            if 'error' in reply: raise RuntimeError(reply['error'])
            return decode(reply['value'])
        return call

    try:
        request=receive()
        if request.get('offline'):
            from model.OfflineMode import enable_offline
            enable_offline()
        ctx=SimpleNamespace()
        for qualified in request['api']:
            group,name=qualified.split('.')
            if not hasattr(ctx,group): setattr(ctx,group,SimpleNamespace())
            setattr(getattr(ctx,group),name,method(qualified))
        namespace={'__name__':'__lex__', **public_classes()}
        if request.get('trial'):
            sys.addaudithook(read_only_trial)
        with contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
            exec(compile(request['code'],'<LEX>','exec'),namespace)
            entry=namespace.get('main')
            if not callable(entry): raise ValueError('请定义 main(inputs, ctx)。')
            result=entry(SimpleNamespace(**decode(request['inputs'])),ctx)
        send({'result':encode(result),'log':log.getvalue()})
    except BaseException as error:
        line=getattr(error,'lineno',None)
        if not line:
            lines=[f.lineno for f in traceback.extract_tb(error.__traceback__) if f.filename=='<LEX>']
            line=lines[-1] if lines else None
        send({'error':str(error)[:4000],'line':line,'log':log.getvalue()})
    finally:
        if own_reader: reader.close()
        if own_writer: writer.close()
    return 0


if __name__=='__main__':
    sys.exit(main())
