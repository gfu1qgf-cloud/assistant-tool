"""Unpack only freshly downloaded inventory material, without trusting paths."""
from lzma import LZMAError
from pathlib import Path, PurePosixPath
import os
import re
import shutil
import stat
import tarfile
import zipfile

from model.AppDataStorage import data_directory, data_file, data_io


ARCHIVES = ('.zip','.7z','.tar.gz','.tar.bz2','.tar.xz','.tgz','.tbz2','.txz','.tar')
UNSUPPORTED = ('.rar','.gz','.bz2','.xz')
MAX_FILES = 20000
MAX_BYTES = 32 * 1024**3
BLOCK = 1024 * 1024
ARCHIVE_ERRORS = (OSError, ValueError, RuntimeError, EOFError, LZMAError, zipfile.BadZipFile, tarfile.TarError)
_RESERVED = re.compile(r'(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)',re.I)


def suffix(path):
    name=Path(path).name.casefold()
    return next((ext for ext in (*ARCHIVES,*UNSUPPORTED) if name.endswith(ext)), '')


def _parts(name):
    name=name.replace('\\','/').rstrip('/')
    parts=name.split('/')
    if (not name or len(parts)>30 or any(not item or item in {'.','..'} or item.endswith((' ','.'))
            or _RESERVED.match(item) or re.search(r'[<>:"|?*\x00-\x1f]',item) for item in parts)
            or PurePosixPath(name).is_absolute()):
        raise ValueError('压缩包包含不安全的文件路径。')
    return tuple(parts)


def _members(archive,ext,check):
    parsed=[]
    paths={}
    total=0
    entries=archive.infolist() if ext=='.zip' else archive.list() if ext=='.7z' else archive
    for entry in entries:
        check()
        if len(parsed)>=MAX_FILES:
            raise ValueError('压缩包内文件过多。')
        if ext=='.zip':
            mode=stat.S_IFMT(entry.external_attr>>16)
            directory=entry.is_dir()
            if entry.flag_bits & 1 or mode not in {0,stat.S_IFDIR,stat.S_IFREG} or (mode==stat.S_IFDIR and not directory):
                raise ValueError('不自动解压加密条目、链接或特殊文件。')
            name,size=entry.orig_filename,entry.file_size
        elif ext=='.7z':
            directory=entry.is_directory
            if entry.is_symlink or not (directory or entry.is_file):
                raise ValueError('不自动解压链接或特殊文件。')
            name,size=entry.filename,entry.uncompressed
        else:
            directory=entry.isdir()
            if not directory and (not entry.isfile() or entry.issparse()):
                raise ValueError('不自动解压链接或特殊文件。')
            name,size=entry.name,entry.size
        parts=_parts(name)
        for depth in range(1,len(parts)+1):
            prefix=parts[:depth]
            key=tuple(item.casefold() for item in prefix)
            is_dir=directory or depth<len(parts)
            prior=paths.get(key)
            if prior is not None and (prior!=(prefix,True) or not is_dir):
                raise ValueError('压缩包包含重名路径或文件／目录冲突。')
            paths[key]=(prefix,is_dir)
        if not directory:
            if size<0:
                raise ValueError('压缩包文件大小无效。')
            total+=size
            if total>MAX_BYTES:
                raise ValueError('解压后的文件超过 32 GiB。')
        parsed.append((entry,parts,directory,size))
    if not any(not row[2] for row in parsed):
        raise ValueError('压缩包里没有可解压的文件。')
    return parsed,total


def _unpack_zip_tar(stream, stage, ext, check):
    is_zip=ext=='.zip'
    with (zipfile.ZipFile(stream) if is_zip else tarfile.open(fileobj=stream,mode='r:*')) as archive:
        members,total=_members(archive,ext,check)
        if total>shutil.disk_usage(stage).free:
            raise ValueError('磁盘空间不足，未解压。')
        for member,parts,directory,size in members:
            check()
            dst=stage.joinpath(*parts)
            if directory:
                data_directory(dst).ensure()
                continue
            data_directory(dst.parent).ensure()
            read=archive.open(member) if is_zip else archive.extractfile(member)
            if read is None:
                raise ValueError('无法读取压缩包条目。')
            count=0
            with read, data_file(dst).open('xb') as output:
                while block:=read.read(BLOCK):
                    check()
                    count+=len(block)
                    if count>size:
                        raise ValueError('解压文件超出声明大小。')
                    output.write(block)
            if count!=size:
                raise ValueError('解压文件大小不完整。')


def decode_archive(stream, stage, ext, check):
    """Fully check and decode a supported archive into a caller-owned staging directory."""
    if ext not in ARCHIVES:
        raise ValueError('当前自动解压支持 ZIP、7z 和 TAR 系列；此格式保留原包。')
    if ext == '.7z':
        try:
            from model.InventorySevenZip import unpack_seven_zip
        except ImportError as error:
            raise ValueError('缺少 7z 解码依赖，请重新安装程序依赖。') from error
        unpack_seven_zip(stream, stage, check)
    else:
        _unpack_zip_tar(stream, stage, ext, check)


def unpack_download(path, *, cancelled=None):
    """Return the published directory; delete the original only after all entries finish."""
    path=Path(path).absolute()
    ext=suffix(path)
    if ext not in ARCHIVES:
        raise ValueError('当前自动解压支持 ZIP、7z 和 TAR 系列；此格式保留原包。')
    stem=path.name[:-len(ext)]
    if len(_parts(stem))!=1:
        raise ValueError('压缩包的同名文件夹不安全。')
    initial_stat=path.lstat()
    if not stat.S_ISREG(initial_stat.st_mode):
        raise ValueError('压缩包不是普通的本地文件。')

    def stamp(info):
        return info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns

    def check_source(info):
        if stamp(info)!=stamp(initial_stat):
            raise ValueError('解压期间原压缩包发生变化，未删除。')

    def check():
        if cancelled and cancelled():
            raise InterruptedError('解压已取消，保留原压缩包。')

    root=path.parent.resolve()
    stage=Path(data_io.mkdtemp(prefix='.inventory-unpack-',dir=str(root)))
    target=None
    try:
        with data_file(path).open('rb') as stream:
            check_source(os.fstat(stream.fileno()))
            decode_archive(stream, stage, ext, check)
        check()
        check_source(path.lstat())
        for index in range(1,10001):
            target=root/(stem if index==1 else f'{stem} ({index})')
            if not target.exists() and not target.is_symlink():
                # Windows directory rename never replaces an existing target.
                try:
                    data_io.rename(stage,target)
                except FileExistsError:
                    continue
                break
        else:
            raise ValueError('同名解压目录过多。')
    finally:
        if stage.exists() and stage.resolve().parent==root and stage.name.startswith('.inventory-unpack-'):
            data_io.rmtree(stage,ignore_errors=True)
    check_source(path.lstat())
    data_file(path).unlink()
    return target


def finish_download(path, enabled, *, log=None, cancelled=None):
    if not enabled or not suffix(path):
        return Path(path),False
    try:
        target=unpack_download(path,cancelled=cancelled)
    except ARCHIVE_ERRORS as error:
        if log:
            log(f'{Path(path).name}：未能自动解压／删除原包，原包保留。{error}')
        return Path(path),False
    if log:
        log(f'{Path(path).name}：已解压到 {target.name}，原压缩包已删除。')
    return target,True
