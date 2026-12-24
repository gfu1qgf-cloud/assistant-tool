"""Small vision inputs from frozen reference copies, never live source paths."""
import base64
import hashlib
import io
from pathlib import Path
import re
from PIL import Image
from model.AIImages import normalize_image
from model.AppDataStorage import data_directory

JOB_ID = re.compile(r'[a-f0-9]{32}')
SNAPSHOT_NAME = re.compile(r'([a-f0-9]{64})\.(png|jpg|jpeg|webp)')
SNAPSHOT_FORMATS = {'png': ('PNG', 'image/png'), 'jpg': ('JPEG', 'image/jpeg'),
                    'jpeg': ('JPEG', 'image/jpeg'), 'webp': ('WEBP', 'image/webp')}


def saved_reference_path(root, source):
    try:
        parts = Path(source).relative_to(root).parts
    except ValueError:
        return None
    if (len(parts) == 3 and JOB_ID.fullmatch(parts[0]) and parts[1] == 'references'
            and SNAPSHOT_NAME.fullmatch(parts[2])):
        return parts
    return None


def snapshot_reference(root, source):
    saved = saved_reference_path(root, source)
    if saved is None:
        raw, suffix, mime, width, height = normalize_image(source)
        name = hashlib.sha256(raw).hexdigest() + '.' + suffix
    else:
        job_id, _, name = saved
        expected_hash, suffix = SNAPSHOT_NAME.fullmatch(name).groups()
        with data_directory(Path(root) / job_id / 'references').file(name).open('rb') as snapshot:
            raw = snapshot.read(3 * 1024**2 + 1)
        if len(raw) > 3 * 1024**2 or hashlib.sha256(raw).hexdigest() != expected_hash:
            raise ValueError('已保存的参考图损坏，请重新选择原图。')
        format_name, mime = SNAPSHOT_FORMATS[suffix]
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
            if image.format != format_name or max(width, height) > 2048:
                raise ValueError('已保存的参考图格式或尺寸无效，请重新选择原图。')
            image.verify()
    return raw, {'file': name, 'mime': mime, 'width': width, 'height': height}


def planning_images(root, job):
    if not re.fullmatch(r'[a-f0-9]{32}',job['id']):raise ValueError('参考图任务ID无效。')
    output=[]
    for ref in job['references']:
        name=ref.get('file','')
        if not re.fullmatch(r'[a-f0-9]{64}\.(?:png|jpg|jpeg|webp)',name):raise ValueError('参考图快照名称无效。')
        file=data_directory(Path(root)/job['id']/'references').file(name)
        raw=file.read_bytes()
        if len(raw)>3*1024**2 or hashlib.sha256(raw).hexdigest()!=Path(name).stem:
            raise ValueError('参考图快照内容已改变，未提交文字请求。')
        with Image.open(io.BytesIO(raw)) as original:
            if original.width*original.height>40000000:raise ValueError('参考图尺寸异常。')
            image=original.convert('RGBA')
            image.thumbnail((768,768),Image.Resampling.LANCZOS)
            canvas=Image.new('RGB',image.size,'white');canvas.paste(image,mask=image.getchannel('A'))
            for side,quality in ((768,80),(768,65),(512,65),(384,60)):
                canvas.thumbnail((side,side),Image.Resampling.LANCZOS)
                stream=io.BytesIO();canvas.save(stream,format='JPEG',quality=quality)
                encoded=stream.getvalue()
                if len(encoded)<=192*1024:break
            if len(encoded)>192*1024:raise ValueError('参考图分析预览仍过大，请缩小后重试。')
        output.append({'type':'input_image','image_url':'data:image/jpeg;base64,'+base64.b64encode(encoded).decode(),
                       'detail':'high'})
    return output


def recent_reference_items(jobs, root, limit=20):
    """List the latest available copy of each reference, including legacy re-encodes."""
    if limit <= 0:
        return []
    links = {}
    candidates = []

    def origin(digest):
        while digest in links:
            parent = links[digest]
            links[digest] = links.get(parent, parent)
            digest = links[digest]
        return digest

    for job in jobs:
        identifier = job.get('id', '')
        if not isinstance(identifier, str) or not JOB_ID.fullmatch(identifier):
            continue
        sources = job.get('spec', {}).get('references', [])
        for index, ref in enumerate(job.get('references', [])):
            name = ref.get('file') if isinstance(ref, dict) else None
            match = SNAPSHOT_NAME.fullmatch(name) if isinstance(name, str) else None
            if match is None:
                continue
            digest = match[1]
            source = sources[index] if index < len(sources) and isinstance(sources[index], str) else ''
            saved = saved_reference_path(root, source)
            if saved:
                current, previous = origin(digest), origin(Path(saved[2]).stem)
                if current != previous:
                    links[current] = previous
            candidates.append((digest, Path(root) / identifier / 'references' / name,
                               '' if saved else Path(source).name, job.get('created', 0)))

    titles = {}
    for digest, _, title, _ in reversed(candidates):
        if title:
            titles.setdefault(origin(digest), title)

    rows = []
    seen = set()
    for digest, path, _, created in candidates:
        key = origin(digest)
        if key in seen:
            continue
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        rows.append({'path': str(path), 'name': titles.get(key, path.name[:12]), 'created': created})
        seen.add(key)
        if len(rows) >= limit:
            break
    return rows
