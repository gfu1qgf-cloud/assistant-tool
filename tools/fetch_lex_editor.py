"""Fetch Monaco offline runtime from the pinned npm artifact (no npm execution)."""
from argparse import ArgumentParser
import hashlib
from pathlib import Path, PurePosixPath
import shutil
import tarfile
import tempfile
import urllib.request

URL='https://registry.npmjs.org/monaco-editor/-/monaco-editor-0.52.2.tgz'
HASH='18441611999f90e18b75ddd72bcaf2adf5b3dc020ff18ca655788f1c475ec2b52aee6874aab2ab7c72cd09771b07ab139cc2e7399df3b5288a71c885524209c1'
LIMIT=75*1024*1024


def install(archive, destination):
    with archive.open('rb') as stream:
        if hashlib.file_digest(stream,'sha512').hexdigest()!=HASH:
            raise ValueError('Monaco 下载校验失败。')
    destination.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        staged=Path(folder)/'vendor'
        with tarfile.open(archive,'r:gz') as tar:
            total=0
            for item in tar:
                path=PurePosixPath(item.name)
                if '..' in path.parts or path.is_absolute() or '\\' in item.name or ':' in item.name:
                    raise ValueError('Monaco 归档路径无效。')
                if path.parts[:3]==('package','min','vs') and item.isfile():
                    target=staged.joinpath(*path.parts[2:])
                elif path.parts in (('package','LICENSE'),('package','ThirdPartyNotices.txt')) and item.isfile():
                    target=staged/path.name
                else:
                    continue
                total+=item.size
                if total>LIMIT: raise ValueError('Monaco 编辑器文件过大。')
                target.parent.mkdir(parents=True,exist_ok=True)
                with tar.extractfile(item) as src,target.open('xb') as dst:
                    shutil.copyfileobj(src,dst)
        if not (staged/'vs/editor/editor.main.js').is_file():
            raise ValueError('Monaco 缺少编辑器程序。')
        (staged/'VERSION').write_text('0.52.2\n',encoding='ascii')
        if destination.exists():
            if (destination/'VERSION').is_file() and (destination/'VERSION').read_text().strip()=='0.52.2':
                return
            raise ValueError('编辑器目录已有其他版本，未覆盖。')
        staged.rename(destination)


if __name__=='__main__':
    parser=ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path)
    options=parser.parse_args()
    target=Path(__file__).resolve().parents[1]/'PYUI/lex_assets/vendor'
    if options.archive:
        install(options.archive,target)
    else:
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'monaco.tgz'
            with urllib.request.urlopen(URL,timeout=25) as source,path.open('wb') as output:
                data=source.read(LIMIT+1)
                if len(data)>LIMIT: raise ValueError('Monaco 下载过大。')
                output.write(data)
            install(path,target)
    print('LEX · 离线编辑器已就绪')
