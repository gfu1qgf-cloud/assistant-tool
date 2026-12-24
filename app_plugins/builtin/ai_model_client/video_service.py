"""Fixed-origin, single-submit video jobs with recoverable local identity."""
import hashlib
import json
import re
import time
from pathlib import Path
import requests
from model.OfflineMode import require_online
from model.SensitiveData import register_sensitive_values,redact_sensitive_text
from model.AppDataStorage import data_file
from .video_pricing import money,normalize_catalog,TERMINAL

BASE='https://openrouter.ai/api/v1/videos'
JOB_ID=re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$')
MAX_VIDEO_BYTES = 512 * 1024 * 1024


def fingerprint(key):return hashlib.sha256(key.encode('utf8')).hexdigest()


class VideoError(RuntimeError):
    def __init__(self,message,*,definite=False):super().__init__(message);self.definite=definite


class VideoContentUnavailable(VideoError):
    pass


def checked_id(identifier):
    if not isinstance(identifier,str) or not JOB_ID.fullmatch(identifier):raise ValueError('视频任务ID格式无效。')
    return identifier


class VideoAPI:
    def __init__(self,key=None):
        self.key=key
        if key:register_sensitive_values([key])

    def json(self,job,*,identifier=None,body=None,catalog=False):
        require_online('OpenRouter视频');job.check_canceled()
        if body is not None and (catalog or identifier is not None):raise ValueError('视频请求类型无效。')
        url=BASE+('/models' if catalog else '/'+checked_id(identifier) if identifier is not None else '')
        if not catalog and not self.key:raise ValueError('请先配置OpenRouter聊天Key。')
        headers={'Authorization':'Bearer '+self.key} if self.key else {}
        headers['Content-Type']='application/json'
        if body is not None and len(json.dumps(body).encode())>12*1024*1024:raise ValueError('视频描述或图片超过12MB。')
        response=None;deadline=time.monotonic()+90
        try:
            response=requests.request('POST' if body is not None else 'GET',url,headers=headers,json=body,
                timeout=(10,60),allow_redirects=False,stream=True)
            chunks=[];length=0
            for chunk in response.iter_content(65536):
                # A POST response may contain the only copy of a billed job ID.
                # Finish reading it even if the user stopped watching locally.
                if body is None:job.check_canceled()
                length+=len(chunk)
                if length>8*1024*1024 or time.monotonic()>deadline:raise VideoError('视频接口响应过大或超时；未自动重发。')
                chunks.append(chunk)
            try:data=json.loads(b''.join(chunks))
            except (ValueError,UnicodeError):raise VideoError('视频接口返回非JSON数据；未自动重发。') from None
            if not 200<=response.status_code<300 or (isinstance(data,dict) and data.get('error') and not data.get('id')):
                code=response.status_code
                raise VideoError(f'OpenRouter视频接口 HTTP {code}；'+redact_sensitive_text(str(data.get('error','') if isinstance(data,dict) else ''))[:600],
                    definite=400<=code<500)
            if not isinstance(data,dict):raise VideoError('视频接口返回结构无效。')
            return data
        except requests.RequestException as error:
            raise VideoError('视频网络请求未完成（'+type(error).__name__+'）；提交结果可能未知，未自动重发。') from None
        finally:
            if response is not None:response.close()

    def catalog(self,job):return normalize_catalog(self.json(job,catalog=True))

    def download(self,identifier,target,job):
        require_online('下载OpenRouter视频');job.check_canceled()
        url=BASE+'/'+checked_id(identifier)+'/content'
        if not self.key:raise ValueError('请使用提交时的OpenRouter Key。')
        response=None;deadline=time.monotonic()+600;length=0
        try:
            response=requests.request('GET',url,headers={'Authorization':'Bearer '+self.key},params={'index':0},
                timeout=(10,30),allow_redirects=False,stream=True)
            mime=response.headers.get('Content-Type','').split(';')[0].lower()
            if response.status_code in {404,410}:
                raise VideoContentUnavailable(f'OpenRouter 已无法提供这条视频（HTTP {response.status_code}）。文件可能已过期。')
            if response.status_code in {401,403}:
                raise VideoError(f'OpenRouter 拒绝下载（HTTP {response.status_code}）。请检查提交任务时使用的 Key 是否仍有效。')
            if response.status_code!=200 or (not mime.startswith('video/') and mime!='application/octet-stream'):
                raise VideoError(f'OpenRouter 未返回视频文件（HTTP {response.status_code}）。可以重试下载。')
            expected = None
            if response.headers.get('Content-Encoding', 'identity').strip().lower() in ('', 'identity'):
                try:
                    expected = int(response.headers.get('Content-Length', ''))
                except ValueError:
                    pass
            if expected is not None and expected > MAX_VIDEO_BYTES:
                raise VideoError('视频超过512MB，无法保存。')
            output = data_file(target)
            last_progress = float('-inf')
            with output.atomic_writer(binary=True) as stream:
                for chunk in response.iter_content(256*1024):
                    job.check_canceled()
                    length += len(chunk)
                    now = time.monotonic()
                    if length > MAX_VIDEO_BYTES or now > deadline:
                        raise VideoError('视频超过512MB或下载超时，未保存不完整文件。')
                    stream.write(chunk)
                    if chunk and now - last_progress >= .3:
                        percent = min(99, length * 100 // expected) if expected and expected > 0 else None
                        job.report(f'正在下载视频 · 已接收 {length / (1024 ** 2):.1f} MiB', percent)
                        last_progress = now
                job.check_canceled()
                if not length:raise VideoError('视频内容为空。')
                if expected is not None and expected >= 0 and length != expected:
                    raise VideoError('视频大小与服务器声明不符，请重试下载。')
            return str(output.path)
        except requests.RequestException as error:raise VideoError('视频下载未完成（'+type(error).__name__+'），可重试下载，不会重新生成。') from None
        finally:
            if response is not None:response.close()


class VideoJobs:
    """Use the existing private/normal store and its full purge implementation."""
    def __init__(self,store):
        self.store=store;self.is_private=store.is_private
        for row in self.rows():
            if row['options'].get('state')=='submitting':
                self.update(row['id'],state='unknown',error='上次提交中断，结果未知。请在官方用量核对，未自动再次生成。')

    def rows(self):return self.store.conversations()
    def get(self,identifier):return self.store.get(identifier)

    def default_output(self, row):
        if self.is_private:
            return None
        stamp = time.strftime('%Y%m%d-%H%M', time.localtime(row['created']))
        return self.store.root / 'Outputs' / f'OpenRouter-{stamp}-{row["id"]}.mp4'

    def saved_output(self, row):
        saved = row['options'].get('saved_path')
        if saved:
            path = Path(saved)
            if not path.is_absolute():
                path = self.store.root / path
        else:
            path = self.default_output(row)
        if path is None:
            return None
        output = data_file(path)
        if output.exists() and output.path.is_file():
            return output.path
        return None

    def remember_output(self, identifier, path):
        output = Path(path)
        if not self.is_private and output.is_relative_to(self.store.root):
            output = output.relative_to(self.store.root)
        self.update(identifier, saved_path=str(output), download_pending=False, download_error='')

    def pending_download(self, row):
        options = row['options']
        return (not self.is_private and options.get('download_pending') is True
                and options.get('state') == 'completed' and self.saved_output(row) is None)

    def prepare(self,body,quote,frames,key_name,key_fingerprint):
        params={key:body[key] for key in ('duration','generate_audio','size','resolution','aspect_ratio') if key in body}
        options=dict(kind='openrouter_video',state='prepared',params=params,quote=quote,
            key_name=key_name,key_fingerprint=key_fingerprint,server_id=None,actual=None,error='',frame_types=list(frames))
        identifier=self.store.create('openrouter',body['model'],options)
        images=[self.store.import_image(value,name=kind+'.png') for kind,value in frames.items()]
        self.store.begin_request(identifier,body['prompt'],images,'openrouter',body['model'])
        return identifier

    def body(self,identifier):
        row=self.get(identifier);options=row['options'];messages=self.store.messages(identifier)
        if not messages:raise ValueError('本机视频请求记录不完整。')
        prompt=messages[0];body=dict(model=row['model'],prompt=prompt['text'],**options['params'])
        types=options['frame_types']
        if len(types)!=len(prompt['images']):raise ValueError('视频图片绑定不完整。')
        if types:
            frames=[]
            for kind,image in zip(types,prompt['images']):
                encoded=self.store.encoded_image(image)
                frames.append(dict(type='image_url',frame_type=kind,image_url={'url':'data:'+encoded['mime']+';base64,'+encoded['data']}))
            body['frame_images']=frames
        return body

    def update(self,identifier,**changes):
        with self.store.connection() as db:
            row=db.execute('SELECT options FROM conversations WHERE id=?',(identifier,)).fetchone()
            if row is None:raise ValueError('本机视频任务已不存在。')
            options=json.loads(row['options']);options.update(changes)
            db.execute('UPDATE conversations SET options=?,updated=? WHERE id=?',(json.dumps(options,ensure_ascii=False),time.time(),identifier))
            if options.get('state')!='submitting':
                db.execute("UPDATE messages SET status='done' WHERE conversation=?",(identifier,))

    def claim(self,identifier):
        with self.store.connection() as db:
            row=db.execute('SELECT options FROM conversations WHERE id=?',(identifier,)).fetchone()
            options=json.loads(row['options']) if row else {}
            if options.get('state')!='prepared':return False
            options['state']='submitting'
            # Compare-and-swap also protects separate store instances/processes.
            return db.execute('UPDATE conversations SET options=?,updated=? WHERE id=? AND options=?',
                (json.dumps(options,ensure_ascii=False),time.time(),identifier,row['options'])).rowcount==1

    def apply(self,identifier,response):
        row=self.get(identifier);options=row['options'];bound=options.get('server_id')
        server_id=checked_id(response.get('id'))
        if bound is not None and server_id!=bound:raise ValueError('返回的视频任务ID与本机记录不一致。')
        state=response.get('status')
        if state not in TERMINAL|{'pending','in_progress'}:raise ValueError('视频接口返回未知任务状态。')
        usage=response.get('usage') or {};actual=row['options'].get('actual')
        error=redact_sensitive_text(str(response.get('error') or ''))[:1000]
        if isinstance(usage,dict) and usage.get('cost') is not None:
            try:actual=str(money(usage['cost']))
            except ValueError:actual=None;error+=' 接口费用格式无效，请到官方账单核对。'
        changes = dict(server_id=server_id, state=state, actual=actual, error=error)
        if not self.is_private and state == 'completed' and options.get('state') != 'completed':
            # Commit the download intent with the response, even if the dialog
            # closes before it receives the worker's completion signal.
            if not options.get('saved_path'):
                changes.update(download_pending=True, download_error='')
        self.update(identifier, **changes)

    def bind(self,identifier,server_id):
        row=self.get(identifier)
        if row['options'].get('server_id'):raise ValueError('这条记录已绑定云端任务。')
        if any(other['id']!=identifier and other['options'].get('server_id')==server_id for other in self.rows()):
            raise ValueError('这个云端任务已绑定另一条本机记录，请查询原记录。')
        self.update(identifier,server_id=checked_id(server_id),state='pending',error='手动绑定任务ID，等待核对状态。')

    def purge(self,identifier):
        self.store.purge_conversation(identifier);self.store.resume_purges()


def submit_video(payload,job,*,jobs,api_factory=VideoAPI):
    require_online('提交OpenRouter视频');job.check_canceled()
    identifier=payload['identifier'];row=jobs.get(identifier)
    if fingerprint(payload['key'])!=row['options']['key_fingerprint']:raise ValueError('视频提交Key不一致。')
    if time.time()-row['options']['quote'].get('fetched_at',0)>300:raise ValueError('价格快照超过5分钟，请重新核对；未提交。')
    body=jobs.body(identifier)
    if not jobs.claim(identifier):return dict(identifier=identifier,submitted=False)
    try:
        response=api_factory(payload['key']).json(job,body=body)
        jobs.apply(identifier,response)
    except Exception as error:
        # Preserve a valid returned job ID even if cost/status parsing failed.
        server_id=None
        if 'response' in locals():
            try:server_id=checked_id(response.get('id'))
            except (ValueError,AttributeError):pass
        jobs.update(identifier,state='pending' if server_id else 'failed' if isinstance(error,VideoError) and error.definite else 'unknown',
            server_id=server_id,error=redact_sensitive_text(str(error))[:1200])
        raise
    return dict(identifier=identifier,submitted=True)


def prepare_and_submit(payload,job,*,jobs,api_factory=VideoAPI):
    job.check_canceled()
    identifier=jobs.prepare(payload['body'],payload['quote'],payload['frames'],payload['key_name'],fingerprint(payload['key']))
    return submit_video(dict(identifier=identifier,key=payload['key']),job,jobs=jobs,api_factory=api_factory)


def poll_video(payload,job,*,jobs,api_factory=VideoAPI):
    row=jobs.get(payload['identifier']);options=row['options']
    if fingerprint(payload['key'])!=options['key_fingerprint']:raise ValueError('请切回提交此任务时使用的OpenRouter Key，再查询或下载。')
    response=api_factory(payload['key']).json(job,identifier=checked_id(options.get('server_id')))
    jobs.apply(row['id'],response)
    return dict(identifier=row['id'])


def download_video(payload,job,*,jobs,api_factory=VideoAPI):
    row=jobs.get(payload['identifier']);options=row['options']
    if fingerprint(payload['key'])!=options['key_fingerprint']:raise ValueError('下载Key与原提交不一致。')
    if options.get('state')!='completed':raise ValueError('请等视频生成完成后再下载。')
    if payload.get('automatic'):
        existing = jobs.saved_output(row)
        if existing is not None:
            jobs.remember_output(row['id'], existing)
            return dict(identifier=row['id'], path=str(existing))
    try:
        path = api_factory(payload['key']).download(options['server_id'], payload['target'], job)
    except VideoContentUnavailable as error:
        if not jobs.is_private:
            jobs.update(row['id'], download_pending=False, download_error=str(error))
        raise
    jobs.remember_output(row['id'], path)
    return dict(identifier=row['id'],path=path)


def copy_video(payload, job):
    source = data_file(payload['source'])
    target = data_file(payload['target'])
    if source.path != target.path:
        with source.open('rb') as original, target.atomic_writer(binary=True) as copy:
            while chunk := original.read(256 * 1024):
                job.check_canceled()
                copy.write(chunk)
            job.check_canceled()
    return dict(path=str(target.path))


def purge_video(payload,job,*,jobs):
    job.check_canceled()
    jobs.purge(payload['identifier'])
    return dict(identifier=payload['identifier'])
