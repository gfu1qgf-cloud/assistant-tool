"""Local directory of independent VeraCrypt profiles, not a private data store."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import unicodedata

from .FirstRun import RECOMMENDED_WHISPER_MODEL, initial_settings
from .PrivateDataCatalog import BOOTSTRAP, PROFILE_INDEX, no_reparse
from .ProtectedStorage import (StorageUnavailable, active_volume_id, atomic_json, binding_from_marker,
                               initialize_empty_volume, read_bootstrap, read_marker, same_storage_marker,
                               valid_binding)

ORIGINAL_NAME = '原有配置'
PROFILE_LIMIT = 64


@dataclass(frozen=True)
class StorageProfile:
    name: str
    binding: dict
    legacy: bool = False

    @property
    def storage_id(self):
        return self.binding['storage_id']

    @property
    def volume_ids(self):
        return {self.binding['volume_id'], active_volume_id(self.binding)}


@dataclass(frozen=True)
class ProfileTarget:
    volume: object
    recovery_name: str = ''


def profile_name(value):
    name = value.strip() if isinstance(value, str) else ''
    if not 1 <= len(name) <= 40 or any(char in '<>' or unicodedata.category(char).startswith('C') for char in name):
        raise ValueError('配置名称须为 1–40 个可见字符。')
    if name == ORIGINAL_NAME:
        raise ValueError('「原有配置」是保留名称，请换一个。')
    return name


def read_profiles(program_root, legacy=None):
    """Include the old bootstrap as-is. Never replace a damaged index."""
    profiles = [StorageProfile(ORIGINAL_NAME, legacy, True)] if legacy is not None else []
    path = Path(program_root) / PROFILE_INDEX
    if not os.path.lexists(path):
        return tuple(profiles)
    try:
        no_reparse(path, Path(program_root))
        if path.stat().st_size > 128 * 1024:
            raise ValueError()
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or set(value) != {'version', 'profiles'} or value['version'] != 1
                or not isinstance(value['profiles'], list) or not 1 <= len(value['profiles']) <= PROFILE_LIMIT):
            raise ValueError()
        for row in value['profiles']:
            if not isinstance(row, dict) or set(row) != {'name', 'binding'} or not valid_binding(row['binding']):
                raise ValueError()
            name = profile_name(row['name'])
            profile = StorageProfile(name, row['binding'])
            if any(other.name.casefold() == name.casefold() or other.storage_id == profile.storage_id
                   or other.volume_ids & profile.volume_ids for other in profiles):
                raise ValueError()
            profiles.append(profile)
    except (OSError, ValueError, RecursionError):
        raise StorageUnavailable('独立配置索引损坏或不可读。不会覆盖索引或各密盘的数据；请恢复 storage_profiles.json。') from None
    return tuple(profiles)


def volume_marker(volume):
    root = Path(volume.root) / 'AssistantToolData'
    no_reparse(root, Path(volume.root))
    return read_marker(root)


def existing_target(volume, profiles):
    """Return a blank target, or a completed independent copy awaiting registration."""
    if volume.readonly or any(volume.volume_id in profile.volume_ids for profile in profiles):
        return None
    root = Path(volume.root) / 'AssistantToolData'
    no_reparse(root, Path(volume.root))
    if not os.path.lexists(root):
        return ProfileTarget(volume)
    try:
        marker = volume_marker(volume)
        name = profile_name(marker.get('profile_name'))
        if marker['volume_id'] == volume.volume_id and not any(p.storage_id == marker['storage_id'] for p in profiles):
            return ProfileTarget(volume, name)
    except (OSError, ValueError, RecursionError):
        pass
    return None


@contextmanager
def profile_index_lock(program_root):
    # A second startup process must not lose a profile by overwriting an old
    # in-memory index. QLockFile detects a lock left by a dead process.
    from qt_compat import QtCore
    path = no_reparse(Path(program_root) / '.storage_profiles.lock', Path(program_root))
    lock = QtCore.QLockFile(str(path))
    if not lock.tryLock(0):
        raise StorageUnavailable('无法锁定独立配置索引：可能有另一启动窗口正在修改，或程序目录不可写。')
    try:
        yield
    finally:
        lock.unlock()


def _save_profiles(program_root, profiles):
    atomic_json(Path(program_root) / PROFILE_INDEX, {'version': 1, 'profiles': [
        {'name': p.name, 'binding': p.binding} for p in profiles if not p.legacy
    ]})


def create_profile(program_root, provider, selected, name, report=lambda *_: None, *,
                   offline=False, task_path='', model=RECOMMENDED_WHISPER_MODEL):
    name = profile_name(name)
    with profile_index_lock(program_root):
        def load():
            return read_profiles(program_root, read_bootstrap(program_root))

        profiles = load()
        if not profiles:
            raise StorageUnavailable('启动绑定已变更；请关闭窗口并重新启动后再试。')
        if any(p.name.casefold() == name.casefold() for p in profiles):
            raise StorageUnavailable('这个配置名称已存在，请换一个。')
        if sum(not p.legacy for p in profiles) >= PROFILE_LIMIT:
            raise StorageUnavailable('独立配置数量已达上限。')
        volume = provider.verify(selected.volume.root, identity=selected.volume.volume_id,
                                 unique_id=selected.volume.unique_id)
        target = existing_target(volume, profiles)
        if target is None or target.recovery_name != selected.recovery_name:
            raise StorageUnavailable('该卷已绑定、不是空白目标，或数据已变化；未覆盖任何配置。')
        if sum(other.volume_id == volume.volume_id for other in provider.mounted()) != 1:
            raise StorageUnavailable('检测到重复的加密卷身份，请仅挂载要使用的一份再重试。')

        def check_index():
            if load() != profiles:
                raise StorageUnavailable('启动绑定已被其他窗口修改，原配置未改变；请刷新后重试。')

        if target.recovery_name:
            root = Path(volume.root) / 'AssistantToolData'
            marker = volume_marker(volume)
            report('正在登记已有的独立配置，不改卷内文件', 90)
            provider.verify(volume.root, identity=volume.volume_id, unique_id=volume.unique_id)
            if volume_marker(volume) != marker:
                raise StorageUnavailable('登记期间卷内数据已变化，请刷新。')
        else:
            # Do not read the old volume or copy a legacy config, even if mounted.
            seed = initial_settings(program_root, offline=offline, task_path=task_path, model=model)
            root, marker = initialize_empty_volume(provider, volume, seed, report,
                origin='independent_profile', profile_name=name, before_publish=check_index)
        check_index()
        profile = StorageProfile(name, binding_from_marker(marker))
        if any(profile.storage_id == p.storage_id for p in profiles):
            raise StorageUnavailable('这个数据身份已登记。请刷新后选择原配置。')
        try:
            _save_profiles(program_root, (*profiles, profile))
        except OSError:
            raise StorageUnavailable('卷内配置已保留，但无法保存启动索引。请检查程序目录写权限，再从「新建独立配置」登记该卷。') from None
        return root, marker, profile


def save_profile_rebind(program_root, before, after):
    """Called only after bind validated the existing payload and rebind candidate."""
    with profile_index_lock(program_root):
        profiles = read_profiles(program_root, read_bootstrap(program_root))
        current = next((p for p in profiles if p.binding == before), None)
        if current is None or not same_storage_marker(before, after):
            raise StorageUnavailable('所选配置的绑定已变更，请重启并重新确认。')
        updated = StorageProfile(current.name, after, current.legacy)
        if any(updated.volume_ids & p.volume_ids for p in profiles if p != current):
            raise StorageUnavailable('这块卷属于另一套配置，不能重新绑定。')
        if current.legacy:
            atomic_json(Path(program_root) / BOOTSTRAP, after)
        else:
            _save_profiles(program_root, [updated if p == current else p for p in profiles])
