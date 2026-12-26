"""Decode 7z data while keeping filesystem paths under application control."""
from contextlib import ExitStack
import shutil
from struct import error as StructError

from py7zr import SevenZipFile
from py7zr.exceptions import AbsolutePathError, ArchiveError, PasswordRequired
from py7zr.io import Py7zIO, WriterFactory

from model.AppDataStorage import data_directory, data_file
from model.InventoryArchive import MAX_BYTES, _members, _parts


class _BoundedWriter(Py7zIO):
    def __init__(self, output, limit, check):
        self.output = output
        self.limit = limit
        self.check = check
        self.count = 0

    def write(self, data):
        self.check()
        if self.count + len(data) > self.limit:
            raise ValueError("解压文件超出声明大小。")
        written = self.output.write(data)
        if written != len(data):
            raise OSError("未完整写入解压文件。")
        self.count += written
        return written

    def read(self, size=None):
        raise OSError("解压输出只可写入。")

    def seek(self, offset, whence=0):
        raise OSError("解压输出不允许改变写入位置。")

    def seekable(self):
        return False

    def flush(self):
        self.output.flush()

    def size(self):
        return self.count

    def close(self):
        self.output.close()
        if self.count != self.limit:
            raise ValueError("解压文件大小不完整。")


class _StageFactory(WriterFactory):
    def __init__(self, stage, pending, check, resources):
        self.stage = stage
        self.pending = pending
        self.check = check
        self.resources = resources
        self.writers = []

    def create(self, filename):
        self.check()
        parts = _parts(filename)
        if parts not in self.pending:
            raise ValueError("解压输出不是已校验的文件。")
        dst = self.stage.joinpath(*parts)
        data_directory(dst.parent).ensure()
        output = self.resources.enter_context(data_file(dst).open("xb"))
        writer = _BoundedWriter(output, self.pending.pop(parts), self.check)
        self.writers.append(writer)
        return writer


def unpack_seven_zip(stream, stage, check):
    try:
        # File input keeps py7zr extraction serial. No output path is given to
        # the library: only our write-only streams can create staged files.
        with SevenZipFile(stream, max_extract_size=MAX_BYTES) as archive, ExitStack() as resources:
            if archive.needs_password():
                raise ValueError("此 7z 压缩包需要密码。")
            members, total = _members(archive, ".7z", check)
            if total > shutil.disk_usage(stage).free:
                raise ValueError("磁盘空间不足，未解压。")
            pending = {}
            for _member, parts, directory, size in members:
                check()
                if directory:
                    data_directory(stage.joinpath(*parts)).ensure()
                else:
                    pending[parts] = size
            outputs = _StageFactory(stage, pending, check, resources)
            archive.extractall(factory=outputs)
            if pending or any(not w.output.closed or w.count != w.limit for w in outputs.writers):
                raise ValueError("7z 解压不完整。")
    except PasswordRequired as error:
        raise ValueError("此 7z 压缩包需要密码。") from error
    except (ArchiveError, AbsolutePathError, IndexError, OverflowError, StructError) as error:
        raise ValueError("7z 压缩包损坏或使用不支持的压缩算法。") from error
    except (OSError, ValueError, RuntimeError, EOFError):
        raise  # Keep the existing cancellation, file-size and I/O messages.
    except Exception as error:
        # Optional native codecs have their own exception types. A bad archive
        # must not turn an already successful download into a failed job.
        raise ValueError(f"7z 解码失败（{type(error).__name__}）。") from error
