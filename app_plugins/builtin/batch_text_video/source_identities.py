"""Resolve protected media paths with one fresh directory scan per dense folder."""
import os
from pathlib import Path, PureWindowsPath
import stat

from .store import file_identity


def source_identities(paths, *, identify=file_identity):
    groups = {}
    for path in dict.fromkeys(paths):
        parsed = Path(path)
        groups.setdefault(str(parsed.parent), {})[parsed.name] = path

    result = set()
    for parent, sources in groups.items():
        direct = set()
        if len(sources) >= 16:
            try:
                directory = Path(parent).resolve()
                with os.scandir(directory) as entries:
                    for index, entry in enumerate(entries):
                        # Keep a sparse pool in a large folder from turning into
                        # a full disk scan. Unseen names take the original path.
                        if index >= 8 * len(sources):
                            break
                        if entry.name in sources and _ordinary_file(entry):
                            result.add(os.path.normcase(entry.path))
                            direct.add(entry.name)
                            if len(direct) == len(sources):
                                break
            except OSError:
                pass
        result.update(identify(path) for name, path in sources.items() if name not in direct)
    return result


def _ordinary_file(entry):
    if not entry.is_file(follow_symlinks=False):
        return False
    if os.name != 'nt':
        return True
    # Win32 may interpret these names differently from the directory listing.
    name = entry.name
    if name.endswith((' ', '.')) or ':' in name or PureWindowsPath(name).is_reserved():
        return False
    # is_file alone can classify non-symlink reparse points as ordinary files.
    attributes = entry.stat(follow_symlinks=False).st_file_attributes
    return not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
