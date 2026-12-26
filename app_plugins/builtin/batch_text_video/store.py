"""Private plugin data. No credentials and no writes to the host configuration."""
from contextlib import contextmanager
import copy
from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
import threading
import uuid

from app_paths import DATA_ROOT as APP_ROOT
from model.AppDataStorage import data_file, data_directory
from .export_destination import DEFAULTS as DESTINATION_DEFAULTS, normalized as normalize_destination
from .layers import DEFAULT_LAYERS, normalize_layers
from .effects import blur_strength
from .voice_effects import DEFAULTS as VOICE_FX_DEFAULTS, normalized as normalize_voice_fx
from .audio_track_fx import DEFAULTS as AUDIO_TRACK_FX_DEFAULTS
from .image_background import DEFAULTS as IMAGE_BACKGROUND_DEFAULTS, normalized as normalize_image_background
from .canvas_settings import DEFAULTS as CANVAS_DEFAULTS, normalized as normalize_canvas

SCHEMES = {"static_text": "静态文字版"}
DEFAULTS = {
    "scheme": "static_text", **CANVAS_DEFAULTS, **DESTINATION_DEFAULTS, "fit": "contain",
    "auto_crop_black_bars": True,
    "pool_exclusions": {},
    "geometry_units": "percent", "show_layer_bounds": True,
    "background_tint_color":"#000000","background_tint_strength":0,
    "background_blur":0,
    "vertical": "center", "title_align": "center", "body_align": "left",
    "font": "Segoe UI", "title_min": 36, "title_max": 64,
    "body_min": 26, "body_max": 42, "title_color": "#d3e55a",
    "body_color": "#ffffff", "margin_x": 8, "margin_top": 8,
    "margin_bottom": 18, "line_spacing": 1.15, "gap": 22,
    "darkness": 14, "music_volume": 70, "keep_audio": False, "music_pool_id": "",
    "skip_silence": True, "silence_db": -50, "silence_seconds": 0.6,
    "fade_seconds": 0.5, "overwrite": False, "keep_media_cache": True, "media_cache_directory": "",
    "output_dir": "", "ffmpeg_path": "",
    "video_encoder": "auto", "encoder_fallback": True, "export_workers": 1, "export_quality": "high",
    "use_voice": False, "voice_pool_id": "", "voice_pool_mode": "task", "music_enabled": True,
    "duration_strategy": "loop", "loop_transition": "fade",
    "unvoiced_duration_mode": "source", "unvoiced_duration_seconds": 15.0,
    "transition_seconds": 0.4, "min_speed": 0.5, "slow_interpolation": "repeat",
    "voice_volume": 100, "voice_music_volume": 25,
    "voice_eq": True, "eq_frequency": 1500, "eq_width": 2.0, "eq_gain": -9,
    "voice_duck": True, "duck_threshold_db": -30, "duck_ratio": 6,
    "duck_attack_ms": 20, "duck_release_ms": 350,
    **VOICE_FX_DEFAULTS,
    **AUDIO_TRACK_FX_DEFAULTS,
    **IMAGE_BACKGROUND_DEFAULTS,
    "layers": DEFAULT_LAYERS,
}
_LOCK = threading.RLock()


def fresh_state():
    from .render_settings import KEYS
    settings = copy.deepcopy(DEFAULTS)
    settings['export_workers'] = 2
    from .shared_music import fresh
    return {"version": 1, "revision": 0, "settings": settings, 'shared_music_pools':[fresh()],
            'render_settings': {key: copy.deepcopy(settings[key]) for key in KEYS},
            "jobs": [], "music": [], "next_music_id": "", "backgrounds": [],
            "copy_pool": [], "image_pool": [], "resource_pools": [], "resource_orders": {}, "active_profile": "default",
            "profiles": [{"id": "default", "name": "默认配置", "data": None}],
            "render_plans": []}


def file_identity(path):
    return os.path.normcase(str(Path(path).resolve()))


def add_paths(items, paths, music=False):
    known = {file_identity(item["path"]) for item in items}
    added = 0
    for path in paths:
        path = Path(path).resolve()
        identity = file_identity(path)
        if not path.is_file() or identity in known:
            continue
        item = {"id": uuid.uuid4().hex, "path": str(path)}
        item.update({"cursor": 0.0, "last_used": "", "audio_key": ""} if music else {
            "title": "", "body": "", "name": path.stem + "_文字版",
            "status": "待生成", "output": "", "error": ""})
        items.append(item)
        known.add(identity)
        added += 1
    return added


class Store:
    def __init__(self, directory=None):
        self.directory = data_directory(directory or APP_ROOT / "BatchTextVideo").path
        from .project_database import DATABASE_NAME
        self.path = self.directory / "state.json"
        self.database = data_file(self.directory / DATABASE_NAME)
        self._database_transaction = None

    @contextmanager
    def _transaction(self, *, write=False):
        from .project_database import ProjectTransaction, project_transaction

        with _LOCK:
            if self._database_transaction is not None:
                yield self._database_transaction
                return
            if not self.database.exists():
                yield None
                return
            with project_transaction(self.database, write=write) as connection:
                self._database_transaction = ProjectTransaction(connection)
                try:
                    yield self._database_transaction
                finally:
                    self._database_transaction = None

    def enable_indexed_storage(self):
        """Migrate a quiescent workspace. Retain the original JSON."""
        from .project_database import import_json
        with _LOCK:
            if not self.database.exists():
                import_json(self.directory, self._load_legacy())

    def _load_legacy(self):
        managed = data_file(self.path)
        return self._normalize_loaded(managed.read_json()) if managed.exists() else fresh_state()

    @staticmethod
    def _normalize_loaded(state):
        if (state.get('version') != 1 or not isinstance(state.get('jobs'), list)
                or not isinstance(state.get('music'), list)):
            raise ValueError('批量文案视频记录格式异常，原数据已保留。')
        from .project_migration import normalize_project
        from .shared_music import normalize as normalize_shared
        from .render_settings import apply_global

        normalize_project(state, DEFAULTS)
        normalize_shared(state)
        if 'profiles' not in state:
            state.update(active_profile='default', profiles=[{'id': 'default', 'name': '默认配置', 'data': None}])
        state.setdefault('render_plans', [])
        if (not isinstance(state['profiles'], list) or not state['profiles'] or
                len({item['id'] for item in state['profiles']}) != len(state['profiles']) or
                not any(item['id'] == state.get('active_profile') for item in state['profiles'])):
            raise ValueError('配置列表格式异常，原数据已保留。')
        return apply_global(state, DEFAULTS)

    def load(self, *, project_ids=(), all_projects=False):
        with self._transaction() as database:
            if database is None:
                return self._load_legacy()
            return self._normalize_loaded(database.load(project_ids, all_projects=all_projects))

    def _hydrate(self, state, *identifiers):
        if self._database_transaction is not None:
            self._database_transaction.hydrate(state, *identifiers)

    def paste_pool_records(self, identifier, target, payload, *, expected_profile_revision):
        """Commit one pool paste against the latest state, with the render guard locked."""
        from .pool_copy import paste_records, rebind
        from .project_migration import profile_data, normalize_project
        from .pools import snapshot
        from .queue_selection import ACTIVE
        with self._transaction(write=True):
            current = Store.load(self)
            profile = next((p for p in current['profiles'] if p['id'] == identifier), None)
            if current['active_profile'] != identifier or profile is None or profile.get('revision', 0) != expected_profile_revision:
                raise ValueError('当前项目已被其他窗口修改，请重新载入后再粘贴。')
            if any(p['profile_id'] == identifier and p['status'] in ACTIVE for p in current['render_plans']):
                raise ValueError('当前项目正在渲染，请结束后再粘贴。')
            data = profile_data(current, identifier, DEFAULTS)
            data['active_profile'] = identifier
            updated, result = paste_records(data, target, payload)
            if result['added']:
                updated['settings']['layers'] = rebind(updated['settings']['layers'], updated, target)
                updated = snapshot(normalize_project(updated, DEFAULTS))
                profile['data'] = copy.deepcopy(updated)
                profile['revision'] = profile.get('revision', 0) + 1
                current.update(updated)
                current['revision'] += 1
                self._write_state(current)
            return current, result

    def save_controls(self, state, expected_revision):
        """A clipboard edit cannot race a render plan submitted by another window."""
        from .queue_selection import ACTIVE
        with self._transaction(write=True):
            current = Store.load(self)
            identifier = state['active_profile']
            if current['active_profile'] != identifier:
                raise ValueError('当前项目已切换，请重新载入后再粘贴控件。')
            if any(p['profile_id'] == identifier and p['status'] in ACTIVE for p in current['render_plans']):
                raise ValueError('当前项目正在渲染，请结束后再粘贴控件。')
            return self.save(state, expected_revision)

    def current_revision(self):
        """Publish guard: read the saved token without rebuilding every layer."""
        with self._transaction() as database:
            if database is not None:
                return database.revision()
            managed = data_file(self.path)
            if not managed.exists():
                return 0
            value = managed.read_json()
            if value.get('version') != 1 or not isinstance(value.get('revision'), int):
                raise ValueError('批量文案视频记录格式异常，未提交成品。')
            return value['revision']

    def _write_state(self, state):
        if self._database_transaction is not None:
            self._database_transaction.save(state)
        else:
            data_file(self.path).write_json(state, separators=(',', ':'))

    def _apply_editor(self, current, edits, *, preserve_project=False):
        """Merge the open project's edits into the latest committed document."""
        from .pools import RESOURCE_KEYS, snapshot
        from .project_migration import normalize_project
        from .render_settings import normalized

        baseline = edits.get('render_settings', current['render_settings'])
        requested = normalized(edits['settings'], DEFAULTS)
        change_globals = requested != baseline and requested != current['render_settings']
        if change_globals and baseline != current['render_settings']:
            raise ValueError('全局渲染设置已被其他窗口修改，请重新载入后再调整。')
        if change_globals:
            current['render_settings'] = requested
        if preserve_project:
            current['settings'].update(current['render_settings'])
            return change_globals

        identifier = edits['active_profile']
        saved = next((p for p in current['profiles'] if p['id'] == identifier), None)
        original = next((p for p in edits['profiles'] if p['id'] == identifier), None)
        if (current['active_profile'] != identifier or saved is None or original is None or
                saved.get('revision', 0) != original.get('revision', 0)):
            raise ValueError('当前项目已被其他窗口或后台任务修改，请重新载入后再操作。')
        changed = any(edits.get(key) != current.get(key) for key in RESOURCE_KEYS)
        if changed:
            data = normalize_project(snapshot(edits), DEFAULTS)
            data['settings'].update(current['render_settings'])
            changed = any(data.get(key) != current.get(key) for key in RESOURCE_KEYS)
            if changed:
                from .queue_selection import ACTIVE
                if any(plan['profile_id'] == identifier and plan['status'] in ACTIVE
                       for plan in current['render_plans']):
                    raise ValueError('当前项目正在渲染，暂时不能保存项目改动。')
                saved['data'] = snapshot(data)
                saved['revision'] = saved.get('revision', 0) + 1
                current.update(data)
        current['settings'].update(current['render_settings'])
        music_changed = bool(edits.get('_shared_music_dirty'))
        if music_changed:
            from .shared_music import merge
            current['shared_music_pools'] = merge(dict(edits), current)
        return changed or change_globals or music_changed

    def commit_editor(self, edits, *, switch_to=None, stage_queue=False, selected_ids=None,
                      preserve_project=False):
        """Save only the open project; switch/stage it in the same transaction."""
        from .pools import snapshot
        from .project_migration import profile_data
        from .render_selection import identifiers

        with self._transaction(write=True):
            state = self.load()
            previous_globals = state['render_settings']
            changed = self._apply_editor(state, edits, preserve_project=preserve_project)
            if switch_to is not None and switch_to != state['active_profile']:
                self._hydrate(state, switch_to)
                outgoing = next(p for p in state['profiles'] if p['id'] == state['active_profile'])
                outgoing['data'] = snapshot(state)
                data = profile_data(state, switch_to, DEFAULTS)
                state.update(data, active_profile=switch_to)
                incoming = next(p for p in state['profiles'] if p['id'] == switch_to)
                incoming['data'] = snapshot(state)
                changed = True
            if stage_queue:
                ids = identifiers(state) if selected_ids is None else selected_ids
                changed = self._set_plan_selection(state, state['active_profile'], ids) or changed
            if changed:
                state['revision'] += 1
                self._write_state(state)
            self._configure_render_slots(state, previous_globals)
            return state

    def _configure_render_slots(self, state, previous):
        if state['render_settings'] != previous:
            from .render_slots import configure
            configure(file_identity(self.path), state['render_settings']['export_workers'])

    def save(self, state, expected_revision, *, touch_profile=True):
        with self._transaction(write=True):
            current = self.load()
            from .render_settings import normalized, apply_global
            baseline = state.get('render_settings', current['render_settings'])
            requested = normalized(state['settings'], DEFAULTS)
            changed_globals = requested != baseline
            if changed_globals and baseline != current['render_settings']:
                raise ValueError('全局渲染设置已被其他窗口修改，请重新载入后再调整。')
            state = copy.deepcopy(state)
            from .shared_music import merge as merge_shared
            merge_shared(state,current)
            state['render_settings'] = requested if changed_globals else copy.deepcopy(current['render_settings'])
            if current["revision"] != expected_revision:
                # A background render may have committed another profile while
                # this editor was open. Merge only that other profile's data.
                same_active = current['active_profile'] == state.get('active_profile')
                old = next((p for p in state.get('profiles', []) if p['id'] == state.get('active_profile')), None)
                live = next((p for p in current['profiles'] if p['id'] == current['active_profile']), None)
                same_profiles = {p['id'] for p in state.get('profiles', [])} == {p['id'] for p in current['profiles']}
                if not (same_active and same_profiles and old and live and
                        old.get('revision', 0) == live.get('revision', 0)):
                    raise ValueError("当前配置已被其他窗口或后台任务修改，请重新载入后再操作。")
                state['profiles'] = [next(p for p in state['profiles'] if p['id'] == live['id'])
                    if p['id'] == live['id'] else copy.deepcopy(p) for p in current['profiles']]
                state['render_plans'] = copy.deepcopy(current.get('render_plans', []))
            apply_global(state, DEFAULTS)
            from .project_migration import normalize_project
            from .pools import snapshot
            normalize_project(state, DEFAULTS)
            state.setdefault("active_profile", "default")
            state.setdefault("profiles", [{"id": "default", "name": "默认配置", "data": None}])
            profile = next(item for item in state["profiles"] if item["id"] == state["active_profile"])
            profile["data"] = snapshot(state)
            if touch_profile:
                profile['revision'] = profile.get('revision', 0) + 1
            state["revision"] = current["revision"] + 1
            self._write_state(state)
            if changed_globals:
                from .render_slots import configure
                configure(file_identity(self.path), state['render_settings']['export_workers'])
            return state

    def profile_state(self, identifier):
        """One profile's saved resources with its own revision token."""
        with self._transaction():
            state = Store.load(self, project_ids=(identifier,))
            profile = next((p for p in state['profiles'] if p['id'] == identifier), None)
            if profile is None:
                raise ValueError('渲染配置已不存在，请重新加入队列。')
            from .project_migration import profile_data
            state.update(profile_data(state, identifier, DEFAULTS))
            state['active_profile'] = identifier
            state['revision'] = profile.get('revision', 0)
            return state

    def save_profile(self, state, expected_revision, identifier):
        """Commit only this profile; never replace the editor's active project."""
        from .pools import snapshot, RESOURCE_KEYS
        from .project_migration import normalize_project
        with self._transaction(write=True) as database:
            if database is not None:
                current = database.header()
                valid = database.revision(identifier) == expected_revision
            else:
                current = Store.load(self)
                profile = next((p for p in current['profiles'] if p['id'] == identifier), None)
                valid = profile is not None and profile.get('revision', 0) == expected_revision
            if not valid:
                raise ValueError('此项目在排队期间被修改，已停止该项目导出；其他项目不受影响。')
            data = {key: copy.deepcopy(state[key]) for key in RESOURCE_KEYS if key in state}
            data = snapshot(normalize_project(data, DEFAULTS))
            data['settings'].update(copy.deepcopy(current['render_settings']))
            from .shared_music import merge as merge_shared
            requested = copy.deepcopy(state)
            current['shared_music_pools'] = merge_shared(requested, current)
            current['revision'] += 1
            revision = expected_revision + 1
            if database is not None:
                database.save_profile(identifier, revision, data)
                database.save_header(current)
            else:
                profile['data'] = copy.deepcopy(data)
                profile['revision'] = revision
                if current['active_profile'] == identifier:
                    current.update(copy.deepcopy(data))
                self._write_state(current)
            requested['revision'] = revision
            return requested

    def save_shared_music(self, pool, expected_revision, *, additions=None):
        """Only global music changes; every project's settings/resources stay intact."""
        from .shared_music import normalize,normalize_pool,get,SharedMusicChanged
        with self._transaction(write=True):
            current=Store.load(self)
            live=get(current,pool['id'])
            if additions is not None:
                from .shared_music import MAX_ITEMS
                value=copy.deepcopy(live);known={file_identity(v['path']) for v in value['items']}
                for item in additions:
                    identity=file_identity(item['path'])
                    if identity not in known:value['items'].append(copy.deepcopy(item));known.add(identity)
                if len(value['items'])>MAX_ITEMS:raise ValueError(f'共享音乐池最多{MAX_ITEMS}首，未添加本批文件。')
                expected_revision=live['revision']
            elif live['revision']!=expected_revision:
                raise SharedMusicChanged('共享音乐池已更新，请刷新后重试。')
            else:value=copy.deepcopy(pool)
            normalize_pool(value)
            value['revision']=expected_revision+1
            current['shared_music_pools']=[value if p['id']==value['id'] else p for p in current['shared_music_pools']]
            normalize(current);current['revision']+=1
            self._write_state(current)
            return copy.deepcopy(value)

    def create_shared_music(self,name):
        from .shared_music import fresh,normalize
        with self._transaction(write=True):
            current=Store.load(self);name=str(name).strip()
            pool=fresh(name,'shared:music:'+uuid.uuid4().hex)
            current['shared_music_pools'].append(pool);normalize(current)
            current['revision']+=1;self._write_state(current)
            return copy.deepcopy(pool)

    def delete_shared_music(self,identifier,expected_revision):
        from .shared_music import get,SharedMusicChanged
        from .project_migration import profile_data
        with self._transaction(write=True):
            current=Store.load(self, all_projects=True);pool=get(current,identifier)
            if pool['revision']!=expected_revision:raise SharedMusicChanged('共享音乐库已更新，请刷新后重试。')
            used = []
            for profile in current['profiles']:
                settings = profile_data(current, profile['id'], DEFAULTS)['settings']
                if settings.get('music_pool_id') == identifier or any(
                    layer.get('kind') == 'audio_visualizer' and layer.get('source') == 'pool'
                    and layer.get('pool_id') == identifier for layer in settings.get('layers', [])):
                    used.append(profile['name'])
            if used:raise ValueError('以下项目仍在使用此库，请先更换音乐来源：'+'、'.join(used[:8]))
            current['shared_music_pools']=[p for p in current['shared_music_pools'] if p['id']!=identifier]
            current['revision']+=1;self._write_state(current)

    def save_render_settings(self, values, *, expected=None):
        from .render_settings import normalized, apply_global
        values = normalized(values, DEFAULTS)
        with self._transaction(write=True):
            current = Store.load(self)
            if expected is not None and expected != current['render_settings'] and values != current['render_settings']:
                raise ValueError('全局渲染设置已被其他窗口修改，请重新载入后再调整。')
            if values != current['render_settings']:
                current['render_settings'] = values
                apply_global(current, DEFAULTS)
                current['revision'] += 1
                self._write_state(current)
            from .render_slots import configure
            configure(file_identity(self.path), current['render_settings']['export_workers'])
            return copy.deepcopy(current['render_settings'])

    def add_render_plan(self, identifier, ids):
        from .project_database import queue_data
        with self._transaction(write=True):
            state = self.load()
            profile = next((p for p in state['profiles'] if p['id'] == identifier), None)
            if profile is None:
                raise ValueError('当前配置已不存在。')
            if any(p['profile_id'] == identifier and p['status'] in {'staged', 'submitted'}
                   for p in state['render_plans']):
                raise ValueError('这个配置已在全局队列中，请先处理或移除原计划。')
            if not ids or len(ids) != len(set(ids)):
                raise ValueError('请选择不重复的待导出视频。')
            jobs = state['jobs'] if state['active_profile'] == identifier else queue_data(profile)['jobs']
            if not set(ids).issubset({job['id'] for job in jobs}):
                raise ValueError('队列中的任务已变化，请重新选择。')
            plan = {'id': uuid.uuid4().hex, 'profile_id': identifier, 'name': profile['name'],
                    'ids': list(ids), 'status': 'staged', 'task_id': '', 'error': ''}
            state['render_plans'].append(plan)
            state['revision'] += 1
            self._write_state(state)
            return plan

    def update_render_plan(self, plan_id, status, task_id='', error='', *, timing=None):
        with self._transaction(write=True):
            state = self.load()
            plan = next((p for p in state['render_plans'] if p['id'] == plan_id), None)
            if plan is None:
                return
            plan.update(status=status, task_id=task_id or plan.get('task_id', ''), error=str(error))
            if isinstance(timing, dict):
                plan['render_timing'] = copy.deepcopy({key: value for key, value in timing.items() if key != 'items'})
            state['revision'] += 1
            self._write_state(state)

    @staticmethod
    def _set_plan_selection(state, identifier, ids, expected_profile_revision=None):
        from .queue_selection import ACTIVE
        from .project_database import queue_data

        profile = next((p for p in state['profiles'] if p['id'] == identifier), None)
        if profile is None:
            raise ValueError('当前项目已不存在。')
        if expected_profile_revision is not None and profile.get('revision', 0) != expected_profile_revision:
            raise ValueError('项目任务已被其他窗口修改，未覆盖渲染勾选。')
        plans = [p for p in state['render_plans'] if p['profile_id'] == identifier]
        if any(p['status'] in ACTIVE for p in plans):
            return False
        jobs = state['jobs'] if state['active_profile'] == identifier else queue_data(profile).get('jobs', [])
        known_ids = [job['id'] for job in jobs]
        ids = list(ids)
        if len(ids) != len(set(ids)) or not set(ids).issubset(known_ids):
            raise ValueError('渲染勾选包含已变化的任务。')
        plan = next((p for p in plans if p['status'] == 'staged'), None)
        if plan and plan['ids'] == ids and plan.get('known_ids') == known_ids:
            return False
        if not ids:
            if plan is None:
                return False
            state['render_plans'].remove(plan)
        elif plan:
            plan.update(ids=ids, known_ids=known_ids, selection_managed=True, error='')
        else:
            state['render_plans'].append(dict(id=uuid.uuid4().hex, profile_id=identifier, name=profile['name'],
                ids=ids, known_ids=known_ids, status='staged', task_id='', error='', selection_managed=True))
        return True

    def sync_render_selection(self, identifier, ids, *, expected_profile_revision=None, with_state=False):
        """Upsert only an unsubmitted plan; never alter an executing snapshot."""
        with self._transaction(write=True):
            state = Store.load(self)
            changed = self._set_plan_selection(state, identifier, ids, expected_profile_revision)
            if changed:
                state['revision'] += 1
                self._write_state(state)
            return (changed, state) if with_state else changed

    def set_render_checks(self, changes, *, expected_profile_revisions=None, editor=None):
        from .queue_selection import apply_checks
        with self._transaction(write=True):
            current = Store.load(self, project_ids=changes)
            previous_globals = current['render_settings']
            editor_changed = False
            if editor is not None:
                editor_changed = self._apply_editor(current, editor)
                active = current['active_profile']
                if expected_profile_revisions is not None and active in changes:
                    previous = next(p for p in editor['profiles'] if p['id'] == active).get('revision', 0)
                    if expected_profile_revisions.get(active) == previous:
                        committed = next(p for p in current['profiles'] if p['id'] == active).get('revision', 0)
                        expected_profile_revisions = {**expected_profile_revisions, active: committed}
            updated, changed = apply_checks(current, changes, expected_profile_revisions, copy_state=False)
            if editor_changed and not changed:
                updated['revision'] += 1
            if changed or editor_changed:
                self._write_state(updated)
            self._configure_render_slots(updated, previous_globals)
            return updated

    def delete_render_jobs(self, selections, *, expected_profile_revisions=None):
        from .queue_selection import remove_jobs
        with self._transaction(write=True):
            current = Store.load(self, project_ids=selections)
            updated, changed = remove_jobs(current, selections, expected_profile_revisions)
            if changed:
                self._write_state(updated)
            return updated

    def replace_visual_asset(self,profile_id,key,identifier,path,*,expected_profile_revision,expected_source=None):
        from .asset_replace import replace
        with self._transaction(write=True):
            result,info=replace(Store.load(self, project_ids=(profile_id,)),profile_id,key,identifier,path,expected_revision=expected_profile_revision,expected_source=expected_source)
            self._write_state(result)
            return result,info

    def stage_task_rerender(self,profile_id,job_id,edited,*,expected_profile_revision):
        from .task_render_config import stage
        with self._transaction(write=True):
            result=stage(Store.load(self, project_ids=(profile_id,)),profile_id,job_id,edited,expected_profile_revision)
            self._write_state(result)
            return result

    def stage_failed_retries(self,selections,*,expected_profile_revisions=None):
        from .queue_selection import stage_failed_retries
        with self._transaction(write=True):
            current=Store.load(self, project_ids=selections)
            updated,changed=stage_failed_retries(current,selections,expected_profile_revisions)
            if changed:self._write_state(updated)
            return updated

    def clear_render_selection(self, identifier):
        with self._transaction(write=True):
            state=Store.load(self, project_ids=(identifier,))
            if any(p['profile_id']==identifier and p['status']=='submitted' for p in state['render_plans']):
                raise ValueError('执行中的项目不可取消勾选；请使用停止／取消任务。')
            profile=next((p for p in state['profiles'] if p['id']==identifier),None)
            if profile is None: return
            data=state if state['active_profile']==identifier else profile.get('data') or {}
            for job in data.get('jobs',[]): job['render_checked']=False
            from .pools import snapshot
            profile['data']=snapshot(data)
            profile['revision']=profile.get('revision',0)+1
            state['render_plans']=[p for p in state['render_plans'] if not (
                p['profile_id']==identifier and p['status']=='staged')]
            state['revision']+=1
            self._write_state(state)

    def remove_render_plan(self, plan_id, *, active_task_ids=(), finished_task_ids=()):
        with self._transaction(write=True):
            state = self.load()
            plan = next((p for p in state['render_plans'] if p['id'] == plan_id), None)
            if plan is None:
                return
            if (plan.get('task_id') in active_task_ids or
                    plan['status'] in {'submitted', 'queued', 'running', 'canceling'}
                    and plan.get('task_id') not in finished_task_ids):
                raise ValueError('渲染计划已提交，请先在后台任务中取消。')
            # Removing a plan must also clear its render intent, otherwise the
            # next table refresh immediately recreates it. Keep selections
            # owned by another pending/executing plan of the same project.
            protected = {identifier for other in state['render_plans']
                if other['id'] != plan_id and other['profile_id'] == plan['profile_id']
                and other['status'] in {'staged', 'submitted'} for identifier in other['ids']}
            profile = next((p for p in state['profiles'] if p['id'] == plan['profile_id']), None)
            if profile is not None:
                self._hydrate(state, plan['profile_id'])
                data = state if state['active_profile'] == plan['profile_id'] else profile.get('data') or {}
                changed = False
                for job in data.get('jobs', []):
                    if job['id'] in plan['ids'] and job['id'] not in protected and job.get('render_checked') is not False:
                        job['render_checked'] = False
                        changed = True
                if changed:
                    from .pools import snapshot
                    profile['data'] = snapshot(data)
                    profile['revision'] = profile.get('revision', 0) + 1
            state['render_plans'] = [p for p in state['render_plans'] if p['id'] != plan_id]
            state['revision'] += 1
            self._write_state(state)

    def read_profile(self, identifier=""):
        """Read one saved project/profile without switching or saving anything."""
        from .project_migration import profile_data
        state = Store.load(self, project_ids=(identifier,) if identifier else ())
        identifier = identifier or state['active_profile']
        selected = next((p for p in state['profiles'] if p['id'] == identifier), None)
        if selected is None:
            raise ValueError('文案视频配置已不存在，请重新选择。')
        data=profile_data(state, identifier, DEFAULTS)
        data['shared_music_pools']=copy.deepcopy(state['shared_music_pools'])
        return selected['name'],data

    def select_profile(self, state, identifier):
        from .pools import snapshot
        from .project_migration import profile_data

        with self._transaction(write=True):
            state = copy.deepcopy(state)
            self._hydrate(state, identifier)
            current = next(item for item in state['profiles'] if item['id'] == state['active_profile'])
            current['data'] = snapshot(state)
            selected = next(item for item in state['profiles'] if item['id'] == identifier)
            if not selected.get('data'):
                raise ValueError('配置没有内容，原配置未更改。')
            state.update(profile_data(state, identifier, DEFAULTS), active_profile=identifier)
            return self.save(state, state['revision'], touch_profile=False)

    def create_profile(self, state, name, clone=False):
        from .pools import snapshot
        name = str(name).strip()
        if not name:raise ValueError('项目名称不能为空。')
        if len(name)>80:raise ValueError('项目名称不能超过80字。')
        if any(item['name']==name for item in state['profiles']):raise ValueError('项目“'+name+'”已存在，请换一个名称。')
        state = copy.deepcopy(state)
        data = snapshot(state) if clone else snapshot(fresh_state())
        from .shared_music import is_shared
        if clone and is_shared(data['settings'].get('music_pool_id')):
            for job in data['jobs']:
                job.pop('shared_music_assignment',None)
                if job.get('render_assignment'):
                    job['render_assignment']['music']=None
                    job['render_assignment']['music_pending']=True
        identifier = uuid.uuid4().hex
        state["profiles"].append({"id": identifier, "name": name, "data": data})
        return self.select_profile(state, identifier)

    def delete_profile(self, identifier, *, expected_profile_revision, finished_task_ids=()):
        """Delete project records only; never touch referenced media files."""
        from .pools import snapshot
        from .render_settings import apply_global
        with self._transaction(write=True):
            state = Store.load(self)
            selected = next((p for p in state['profiles'] if p['id'] == identifier), None)
            if selected is None:
                raise ValueError('项目已不存在，请刷新后再操作。')
            if selected.get('revision', 0) != expected_profile_revision:
                raise ValueError('项目已被其他窗口或后台任务修改，未删除；请重新载入。')
            if any(p['profile_id'] == identifier and p['status'] == 'submitted'
                   and p.get('task_id') not in finished_task_ids
                   for p in state['render_plans']):
                raise ValueError('项目已提交渲染，请先在后台任务中停止或取消，待结束后再删除。')
            state['profiles'] = [p for p in state['profiles'] if p['id'] != identifier]
            state['render_plans'] = [p for p in state['render_plans'] if p['profile_id'] != identifier]
            if not state['profiles']:
                # A fresh identity prevents a stale worker/editor from targeting
                # the replacement via a reused default project identifier.
                fresh = snapshot(fresh_state())
                replacement = {'id': uuid.uuid4().hex, 'name': '默认配置', 'revision': 0, 'data': fresh}
                state['profiles'].append(replacement)
            if state['active_profile'] == identifier:
                replacement = state['profiles'][0]
                self._hydrate(state, replacement['id'])
                if not isinstance(replacement.get('data'), dict):
                    raise ValueError('其他项目的保存内容异常，未删除当前项目。')
                from .project_migration import normalize_project
                data = snapshot(normalize_project(copy.deepcopy(replacement['data']), DEFAULTS))
                state.update(data, active_profile=replacement['id'])
            apply_global(state, DEFAULTS)
            state['revision'] += 1
            self._write_state(state)
            return state

    def completed(self, state, job_id, output, music_plan, sequence_plan=None):
        """Advance the rotation/playhead only after a verified output exists."""
        if not Path(output).is_file():
            raise FileNotFoundError("成品尚未保存，不能推进音乐进度。")
        state = self.completion_state(state, job_id, output, music_plan, sequence_plan)
        return self.save(state, state['revision'])

    def completion_state(self, state, job_id, output, music_plan, sequence_plan=None):
        """Pure reservation/commit calculation; never writes or advances persisted state."""
        state = copy.deepcopy(state)
        if sequence_plan:
            from .components import commit_sequences
            from .audio_visualizer import bind_pools
            layers = bind_pools(state['settings']['layers'], state)
            state["settings"]["layers"] = commit_sequences(layers,sequence_plan)
        job = next(item for item in state["jobs"] if item["id"] == job_id)
        job.update(status="已完成", output=str(output), error="", render_checked=False)
        job.pop('render_from_snapshot',None)
        job.pop('render_dirty',None);job.pop('render_dirty_reason',None)
        if music_plan:
            from .custom_pools import get_pool
            pool_id = music_plan.get("pool_id", "")
            pool = get_pool(state, pool_id, "music") if pool_id else None
            items = pool["items"] if pool else state["music"]
            music = next(item for item in items if item["id"] == music_plan["id"])
            music.update(cursor=music_plan["cursor"], audio_key=music_plan["audio_key"],
                         last_used=datetime.now().astimezone().isoformat(timespec="seconds"))
            index = items.index(music)
            next_id = items[(index + 1) % len(items)]["id"]
            if pool:
                pool["next_id"] = next_id
                from .shared_music import is_shared
                if is_shared(pool_id):state['_shared_music_dirty']=pool_id
            else:
                state["next_music_id"] = next_id
        return state


class ProfileStore(Store):
    """Render worker's profile-scoped view of the shared private state file."""
    def __init__(self, directory, identifier):
        super().__init__(directory)
        self.identifier = identifier

    def load(self):
        return Store.profile_state(self, self.identifier)

    def current_revision(self):
        with self._transaction() as database:
            if database is not None:
                return database.revision(self.identifier)
            value = data_file(self.path).read_json()
            if value.get('version') != 1:
                raise ValueError('批量文案视频记录格式异常，未提交成品。')
            profile = next((p for p in value['profiles'] if p['id'] == self.identifier), None)
            if profile is None:
                raise ValueError('渲染配置已不存在，请重新加入队列。')
            return profile.get('revision', 0)

    def save(self, state, expected_revision):
        return Store.save_profile(self, state, expected_revision, self.identifier)
