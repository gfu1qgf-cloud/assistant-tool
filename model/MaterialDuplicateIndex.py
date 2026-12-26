"""Content-based duplicate checks for files entering the material library."""

from __future__ import annotations

from model.AppDataStorage import data_io, data_file, data_directory

import hashlib
import os
import re
import stat
from collections import defaultdict
from pathlib import Path


_MD5_RE = re.compile(r"[0-9a-fA-F]{32}\Z")


def _digest(path, algorithm, check):
    checksum = hashlib.new(algorithm)
    with data_io.open(Path(path),"rb") as stream:
        while True:
            check()
            chunk = stream.read(4 * 1024 * 1024)
            if not chunk:
                break
            checksum.update(chunk)
    return checksum.hexdigest()


def _version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


class MaterialDuplicateIndex:
    """Scan file sizes once; hash only candidates of the same size.

    Hidden staging directories and partial downloads are deliberately ignored.
    A newly accepted file can be registered so duplicates within one batch are
    caught without rescanning the whole library.
    """

    def __init__(self, roots, *, check=None, inspect=None):
        if isinstance(roots, (str, os.PathLike)):
            roots = [roots]
        self._by_size = defaultdict(list)
        self._digests = {}
        self._known_sizes = {}
        self._check = check or (lambda: None)
        self._inspect = inspect or Path.stat
        for root in roots:
            root = Path(root)
            if not root.is_dir():
                continue
            for directory, children, files in os.walk(root):
                children[:] = [
                    name for name in children
                    if not (name.startswith(".") and name.endswith(".tmp"))
                ]
                for name in files:
                    if name.endswith((".part", ".resume.json", ".complete.json")) or name.startswith("."):
                        continue
                    self.register(Path(directory) / name)

    def register(self, path):
        path = Path(path)
        if path.is_symlink():
            return
        try:
            info = self._inspect(path)
            if not stat.S_ISREG(info.st_mode):
                return
            size = info.st_size
        except (OSError, ValueError):
            return
        key = os.path.normcase(str(path.absolute()))
        if self._known_sizes.get(key) != size:
            self._known_sizes[key] = size
            self._by_size[size].append(path)

    def register_tree(self, path):
        path = Path(path)
        if path.is_file():
            self.register(path)
        elif path.is_dir():
            for child in path.rglob("*"):
                if child.is_file():
                    self.register(child)

    def _matching_size(self, size, exclude=None, *, strict=False):
        excluded = os.path.normcase(str(Path(exclude).absolute())) if exclude else None
        for candidate in self._by_size.get(size, ()):
            self._check()
            if os.path.normcase(str(candidate.absolute())) == excluded:
                continue
            try:
                info = self._inspect(candidate)
                if stat.S_ISREG(info.st_mode) and info.st_size == size:
                    yield candidate
            except (FileNotFoundError, ValueError):
                pass
            except OSError:
                if strict:
                    raise

    def _hash(self, path, algorithm):
        path = Path(path)
        version = _version(self._inspect(path))
        key = (os.path.normcase(str(path.absolute())), version, algorithm)
        if key not in self._digests:
            digest = _digest(path, algorithm, self._check)
            if _version(self._inspect(path)) != version:
                raise OSError("计算文件指纹时内容已变化。")
            self._digests[key] = digest
        return self._digests[key]

    def find_remote_md5(self, size, md5_checksum):
        """Use Drive's byte checksum to avoid transferring a known file."""
        checksum = str(md5_checksum or "").strip()
        if not _MD5_RE.fullmatch(checksum):
            return None
        try:
            size = int(size)
        except (TypeError, ValueError):
            return None
        for candidate in self._matching_size(size):
            try:
                if self._hash(candidate, "md5") == checksum.casefold():
                    return candidate
            except OSError:
                continue
        return None

    def find_same_content(self, path, *, strict=False):
        """Confirm a downloaded/staged file by size and SHA-256."""
        path = Path(path)
        size = self._inspect(path).st_size
        candidates = list(self._matching_size(size, exclude=path, strict=strict))
        if not candidates:
            return None
        digest = self._hash(path, "sha256")
        for candidate in candidates:
            try:
                if self._hash(candidate, "sha256") == digest:
                    return candidate
            except (FileNotFoundError, ValueError):
                pass
            except OSError:
                if strict:
                    raise
        return None
