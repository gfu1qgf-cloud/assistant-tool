"""Galaxy Favorites data model, Windows shortcut & Chrome profile discovery, running detection, and detached launching."""
from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import shlex
import struct
import subprocess
from uuid import uuid4
from model.AppDataStorage import data_file

from qt_compat import QtCore, QtGui, QtWidgets


FAVORITES_FILE = "galaxy_favorites.json"

ORBIT_SPECS = (
    {
        "index": 0,
        "key": "inner",
        "title": "内轨 · 核心常用",
        "short": "内轨",
        "color": "#38BDF8",
        "glow": "#69F7D7",
        "capacity": 8,
    },
    {
        "index": 1,
        "key": "mid",
        "title": "中轨 · 工具与项目",
        "short": "中轨",
        "color": "#A78BFA",
        "glow": "#C084FC",
        "capacity": 12,
    },
    {
        "index": 2,
        "key": "outer",
        "title": "外轨 · 网页与灵感",
        "short": "外轨",
        "color": "#F59E0B",
        "glow": "#FCD34D",
        "capacity": 16,
    },
)

ORBIT_COUNT = len(ORBIT_SPECS)

_PROFILE_DIR_RE = re.compile(r'--profile-directory=(?:"([^"]+)"|(\S+))', re.IGNORECASE)


def orbit_slot_count(orbit_index):
    idx = max(0, min(ORBIT_COUNT - 1, int(orbit_index)))
    return int(ORBIT_SPECS[idx]["capacity"])


@dataclass
class FavoriteItem:
    id: str
    name: str
    target: str
    kind: str = "file"     # "app" | "file" | "folder" | "url"
    orbit: int = 0         # 0 (inner), 1 (mid), 2 (outer)
    order: int = 0
    slot: int = -1         # fixed slot index on orbit (0 .. capacity-1); -1 = auto-assign
    exec_name: str = ""    # lowercase .exe filename if executable/shortcut
    args: str = ""         # optional launch arguments (e.g. --profile-directory="Profile 1")
    icon_path: str = ""    # optional custom .ico/.png path (e.g. Chrome Google Profile.ico)
    app_id: str = ""       # optional Windows AppUserModelID for per-profile running detection

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "target": self.target,
            "kind": self.kind,
            "orbit": int(self.orbit),
            "order": int(self.order),
            "slot": int(self.slot),
            "exec_name": self.exec_name,
            "args": self.args,
            "icon_path": self.icon_path,
            "app_id": self.app_id,
        }

    @classmethod
    def from_dict(cls, row):
        if not isinstance(row, dict):
            return None
        target = str(row.get("target") or "").strip()
        if not target:
            return None
        orbit = row.get("orbit", 0)
        try:
            orbit = max(0, min(ORBIT_COUNT - 1, int(orbit)))
        except (TypeError, ValueError):
            orbit = 0
        try:
            order = int(row.get("order", 0))
        except (TypeError, ValueError):
            order = 0
        raw_slot = row.get("slot", -1)
        try:
            slot = int(raw_slot) if raw_slot is not None else -1
        except (TypeError, ValueError):
            slot = -1
        kind = str(row.get("kind") or infer_target_kind(target))
        if kind not in ("app", "file", "folder", "url"):
            kind = infer_target_kind(target)
        args = str(row.get("args") or "").strip()
        icon_path = str(row.get("icon_path") or "").strip()
        app_id = str(row.get("app_id") or "").strip()
        exec_name = str(row.get("exec_name") or "").strip().lower()
        if Path(target).suffix.lower() == ".lnk":
            info = parse_lnk_info(target)
            if not exec_name:
                exec_name = info["exec_name"]
            if not icon_path:
                icon_path = info["icon_path"]
            if not app_id:
                app_id = info["app_id"]
        elif not exec_name:
            exec_name = resolve_exec_name(target)
        name = str(row.get("name") or default_target_name(target)).strip() or default_target_name(target)
        item_id = str(row.get("id") or uuid4().hex[:12])
        return cls(
            id=item_id,
            name=name,
            target=target,
            kind=kind,
            orbit=orbit,
            order=order,
            slot=slot,
            exec_name=exec_name,
            args=args,
            icon_path=icon_path,
            app_id=app_id,
        )


@dataclass(frozen=True)
class DriftingItem:
    name: str
    target: str
    kind: str
    source: str            # "desktop" | "taskbar"
    exec_name: str = ""
    args: str = ""
    icon_path: str = ""
    app_id: str = ""


def normalize_target(target):
    text = str(target or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if lower.startswith(("http://", "https://")):
        return text
    try:
        return os.path.normpath(text)
    except Exception:
        return text


def target_key(target, args=""):
    base = normalize_target(target).casefold()
    arg_clean = str(args or "").strip().casefold()
    return f"{base}|{arg_clean}" if arg_clean else base


def infer_target_kind(target):
    text = str(target or "").strip()
    lower = text.lower()
    if lower.startswith(("http://", "https://")):
        return "url"
    p = Path(text)
    suffix = p.suffix.lower()
    if suffix == ".url":
        return "url"
    if suffix in (".exe", ".lnk", ".bat", ".cmd", ".msc", ".appref-ms"):
        return "app"
    try:
        if p.is_dir():
            return "folder"
    except OSError:
        pass
    return "file"


def default_target_name(target):
    text = str(target or "").strip()
    lower = text.lower()
    if lower.startswith(("http://", "https://")):
        stripped = text.split("://", 1)[1].rstrip("/")
        host = stripped.split("/", 1)[0]
        if host.startswith("www."):
            host = host[4:]
        return host or text
    p = Path(text)
    if p.suffix.lower() in (".lnk", ".url", ".exe"):
        return p.stem or p.name
    return p.name or text


def extract_profile_dir(arguments):
    """Extract Chrome/Edge --profile-directory value from a command-line argument string."""
    if not arguments:
        return ""
    m = _PROFILE_DIR_RE.search(str(arguments))
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip()


# ---- Lightweight pure-Python Windows .lnk parser (target, args, icon, AppUserModelID) ----

_LNK_INFO_CACHE = {}
_AUMID_FMTID = struct.pack(
    "<IHH8B",
    0x9F4C2855, 0x9F79, 0x4B39,
    0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3,
)


def parse_lnk_info(lnk_path):
    """Parse a Windows .lnk file for target, arguments, icon_path, exec_name, and AppUserModelID."""
    empty = {"target": "", "arguments": "", "icon_path": "", "exec_name": "", "app_id": ""}
    try:
        p = Path(lnk_path)
        if p.suffix.lower() != ".lnk" or not p.is_file():
            return dict(empty)
        stat = p.stat()
        cache_key = (str(p).casefold(), stat.st_mtime_ns, stat.st_size)
        cached = _LNK_INFO_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)
        with data_file(p).open("rb") as stream:
            data = stream.read(4*1024*1024+1)
        if len(data) > 4*1024*1024:
            return dict(empty)
    except OSError:
        return dict(empty)

    info = _parse_lnk_bytes_full(data)
    if len(_LNK_INFO_CACHE) > 512:
        _LNK_INFO_CACHE.clear()
    _LNK_INFO_CACHE[cache_key] = info
    return dict(info)


def resolve_lnk_target(lnk_path):
    return parse_lnk_info(lnk_path)["target"]


def _read_cstr(data, offset, encoding="mbcs"):
    if offset < 0 or offset >= len(data):
        return ""
    end = data.find(b"\x00", offset)
    if end < 0:
        end = len(data)
    try:
        return data[offset:end].decode(encoding, errors="ignore")
    except LookupError:
        return data[offset:end].decode("utf-8", errors="ignore")


def _read_cwstr(data, offset):
    if offset < 0 or offset >= len(data):
        return ""
    pos = offset
    limit = len(data) - 1
    while pos < limit:
        if data[pos] == 0 and data[pos + 1] == 0:
            break
        pos += 2
    return data[offset:pos].decode("utf-16le", errors="ignore")


def _parse_property_store_aumid(block):
    """Extract System.AppUserModel.ID (GUID 9F4C2855-..., PID 5) from a PropertyStoreDataBlock."""
    pos = 0
    n = len(block)
    while pos + 4 <= n:
        storage_size = struct.unpack_from("<I", block, pos)[0]
        if storage_size < 24 or pos + storage_size > n:
            break
        version = block[pos + 4:pos + 8]
        fmtid = block[pos + 8:pos + 24]
        if version == b"1SPS" and fmtid == _AUMID_FMTID:
            vpos = pos + 24
            vend = pos + storage_size
            while vpos + 9 <= vend:
                val_size = struct.unpack_from("<I", block, vpos)[0]
                if val_size < 9 or vpos + val_size > vend:
                    break
                pid = struct.unpack_from("<I", block, vpos + 4)[0]
                if pid == 5 and vpos + 17 <= vend:
                    vt = struct.unpack_from("<H", block, vpos + 9)[0]
                    if vt == 31:  # VT_LPWSTR
                        char_count = struct.unpack_from("<I", block, vpos + 13)[0]
                        raw_start = vpos + 17
                        raw_end = min(vpos + val_size, raw_start + char_count * 2)
                        text = block[raw_start:raw_end].decode("utf-16le", errors="ignore").rstrip("\x00").strip()
                        if text:
                            return text
                vpos += val_size
        pos += storage_size
    return ""


def _parse_lnk_bytes_full(data):
    info = {"target": "", "arguments": "", "icon_path": "", "exec_name": "", "app_id": ""}
    if len(data) < 0x4C:
        return info
    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != 0x4C:
        return info
    flags = struct.unpack_from("<I", data, 0x14)[0]
    pos = 0x4C

    # 1. LinkTargetIDList
    if flags & 0x01:
        if pos + 2 > len(data):
            return info
        id_list_size = struct.unpack_from("<H", data, pos)[0]
        pos += 2 + id_list_size

    # 2. LinkInfo
    if flags & 0x02 and pos + 28 <= len(data):
        info_start = pos
        info_size, info_header_size, info_flags = struct.unpack_from("<III", data, info_start)
        if info_size >= 28 and info_start + info_size <= len(data):
            if info_flags & 0x01:
                local_base_off = struct.unpack_from("<I", data, info_start + 16)[0]
                common_suffix_off = struct.unpack_from("<I", data, info_start + 24)[0]
                local_base = ""
                common_suffix = ""
                if info_header_size >= 0x24 and info_start + 36 <= len(data):
                    uni_base_off = struct.unpack_from("<I", data, info_start + 28)[0]
                    uni_suffix_off = struct.unpack_from("<I", data, info_start + 32)[0]
                    if uni_base_off:
                        local_base = _read_cwstr(data, info_start + uni_base_off)
                    if uni_suffix_off:
                        common_suffix = _read_cwstr(data, info_start + uni_suffix_off)
                if not local_base and local_base_off:
                    local_base = _read_cstr(data, info_start + local_base_off)
                if not common_suffix and common_suffix_off:
                    common_suffix = _read_cstr(data, info_start + common_suffix_off)
                combined = (local_base + common_suffix).strip()
                if combined:
                    info["target"] = combined
        pos += info_size

    # 3. StringData (Name=0x04, RelativePath=0x08, WorkingDir=0x10, Arguments=0x20, IconLocation=0x40)
    is_unicode = bool(flags & 0x80)
    found_strings = {}
    for bit in (0x04, 0x08, 0x10, 0x20, 0x40):
        if not (flags & bit):
            continue
        if pos + 2 > len(data):
            break
        count = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        byte_len = count * 2 if is_unicode else count
        if pos + byte_len > len(data):
            break
        raw = data[pos:pos + byte_len]
        pos += byte_len
        text = raw.decode("utf-16le", errors="ignore") if is_unicode else raw.decode("mbcs", errors="ignore")
        found_strings[bit] = text.strip()

    info["arguments"] = found_strings.get(0x20, "")
    raw_icon = found_strings.get(0x40, "")
    if raw_icon:
        expanded_icon = os.path.expandvars(raw_icon.split(",", 1)[0].strip().strip('"'))
        if expanded_icon and Path(expanded_icon).suffix.lower() in (".ico", ".png", ".bmp"):
            if Path(expanded_icon).is_file():
                info["icon_path"] = expanded_icon

    if not info["target"]:
        for bit in (0x08, 0x40):
            candidate = found_strings.get(bit, "")
            if candidate and ".exe" in candidate.lower():
                info["target"] = candidate
                break

    # 4. ExtraData blocks (look for PropertyStoreDataBlock 0xA0000009 for AppUserModelID)
    while pos + 8 <= len(data):
        block_size, block_sig = struct.unpack_from("<II", data, pos)
        if block_size < 4 or pos + block_size > len(data):
            break
        if block_sig == 0xA0000009 and block_size > 8:
            aumid = _parse_property_store_aumid(data[pos + 8:pos + block_size])
            if aumid:
                info["app_id"] = aumid
        pos += block_size

    # Derive exec_name
    t = info["target"]
    if t:
        tp = Path(t)
        if tp.suffix.lower() == ".exe":
            info["exec_name"] = tp.name.lower()
        else:
            idx = t.lower().find(".exe")
            if idx >= 0:
                info["exec_name"] = Path(t[:idx + 4]).name.lower()

    return info


def resolve_exec_name(target):
    """Return lowercase .exe filename associated with target if it launches an executable."""
    text = str(target or "").strip()
    if not text:
        return ""
    lower = text.lower()
    if lower.startswith(("http://", "https://")):
        return ""
    p = Path(text)
    suffix = p.suffix.lower()
    if suffix == ".exe":
        return p.name.lower()
    if suffix == ".lnk":
        return parse_lnk_info(text)["exec_name"]
    return ""


# ---- Chrome Profile Discovery (Local State) ----

_CHROME_PROFILES_CACHE = {"mtime": None, "data": {}}


def _find_chrome_exe():
    candidates = []
    for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        root = os.environ.get(env_key)
        if root:
            candidates.append(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe")
    for c in candidates:
        if c.is_file():
            return str(c)
    return ""


def _read_profile_name_from_preferences(profile_folder):
    prefs_file = profile_folder / "Preferences"
    if not prefs_file.is_file():
        return ""
    try:
        with data_file(prefs_file).open("rb") as stream:
            data = stream.read(16*1024*1024+1)
        if len(data) > 16*1024*1024:
            return ""
        raw = json.loads(data.decode("utf-8-sig", errors="ignore"))
        prof = raw.get("profile") or {}
        if isinstance(prof, dict):
            return str(prof.get("name") or "").strip()
    except Exception:
        pass
    return ""


def load_chrome_profiles():
    """Discover ALL Chrome profiles from %LOCALAPPDATA%\\Google\\Chrome\\User Data.

    Combines Local State `profile.info_cache` with a direct directory scan of `User Data`
    (catching Default, Profile *, and any other profile folder containing `Preferences`),
    so profiles are never lost if Local State is incomplete or temporarily locked.

    Returns dict keyed by profile directory name (e.g. 'Default', 'Profile 1') with:
    {dir_name, display_name, icon_path, chrome_exe}.
    """
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        return {}
    user_data = Path(local_app) / "Google" / "Chrome" / "User Data"
    if not user_data.is_dir():
        return {}

    local_state = user_data / "Local State"
    try:
        ls_mtime = local_state.stat().st_mtime_ns if local_state.is_file() else 0
        ud_mtime = user_data.stat().st_mtime_ns
        cache_key = (ls_mtime, ud_mtime)
    except OSError:
        cache_key = None

    if cache_key is not None and _CHROME_PROFILES_CACHE["mtime"] == cache_key:
        return dict(_CHROME_PROFILES_CACHE["data"])

    info_cache = {}
    if local_state.is_file():
        try:
            with data_file(local_state).open("rb") as stream:
                data = stream.read(16*1024*1024+1)
            if len(data) > 16*1024*1024:
                raise ValueError("浏览器配置超出读取限制")
            raw = json.loads(data.decode("utf-8-sig", errors="ignore"))
            ic = (raw.get("profile") or {}).get("info_cache") or {}
            if isinstance(ic, dict):
                info_cache = ic
        except Exception:
            info_cache = {}

    chrome_exe = _find_chrome_exe()
    profiles = {}

    # 1. All profiles recorded in Local State info_cache whose directory exists
    for dir_name, meta in info_cache.items():
        if not isinstance(meta, dict):
            continue
        profile_folder = user_data / dir_name
        if not profile_folder.is_dir():
            continue
        display_name = (
            str(meta.get("name") or "").strip()
            or str(meta.get("shortcut_name") or "").strip()
            or str(meta.get("gaia_given_name") or "").strip()
            or _read_profile_name_from_preferences(profile_folder)
            or dir_name
        )
        ico = profile_folder / "Google Profile.ico"
        icon_path = str(ico) if ico.is_file() else ""
        profiles[dir_name] = {
            "dir_name": dir_name,
            "display_name": display_name,
            "icon_path": icon_path,
            "chrome_exe": chrome_exe,
        }

    # 2. Direct directory scan supplement for any profile folder not in info_cache
    skip_dirs = {"system profile", "guest profile"}
    try:
        for entry in user_data.iterdir():
            if not entry.is_dir():
                continue
            dir_name = entry.name
            if dir_name in profiles or dir_name.casefold() in skip_dirs:
                continue
            is_standard = (dir_name == "Default" or dir_name.startswith("Profile "))
            if not is_standard and not (entry / "Preferences").is_file():
                continue
            display_name = _read_profile_name_from_preferences(entry) or dir_name
            ico = entry / "Google Profile.ico"
            icon_path = str(ico) if ico.is_file() else ""
            profiles[dir_name] = {
                "dir_name": dir_name,
                "display_name": display_name,
                "icon_path": icon_path,
                "chrome_exe": chrome_exe,
            }
    except OSError:
        pass

    _CHROME_PROFILES_CACHE["mtime"] = cache_key
    _CHROME_PROFILES_CACHE["data"] = profiles
    return dict(profiles)


# ---- Running Process & Per-Window AppUserModelID Detection ----

_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", _GUID),
        ("pid", wintypes.DWORD),
    ]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("ptr_val", ctypes.c_void_p),
        ("pad", ctypes.c_void_p),
    ]


def get_running_exe_names():
    """Return frozenset of lowercase running .exe names on Windows (zero external dependencies)."""
    if os.name != "nt":
        return frozenset()
    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot == _INVALID_HANDLE_VALUE or not snapshot:
        return frozenset()
    names = set()
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                exe = entry.szExeFile
                if exe:
                    names.add(exe.lower())
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    except Exception:
        pass
    finally:
        kernel32.CloseHandle(snapshot)
    return frozenset(names)


def get_running_app_ids():
    """Return frozenset of lowercase AppUserModelIDs of currently open visible Windows taskbar windows.

    Allows distinguishing individual running Chrome/Edge/PWA profiles even when they share one browser process.
    """
    if os.name != "nt":
        return frozenset()
    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32

    iid_prop_store = _GUID(
        0x886D8EEB, 0x8CF2, 0x4446,
        (ctypes.c_ubyte * 8)(0x8D, 0x02, 0xCD, 0xBA, 0x1D, 0xBD, 0xCF, 0x99),
    )
    pkey_aumid = _PROPERTYKEY(
        _GUID(
            0x9F4C2855, 0x9F79, 0x4B39,
            (ctypes.c_ubyte * 8)(0xA8, 0xD0, 0xE1, 0xD4, 0x2D, 0xE1, 0xD5, 0xF3),
        ),
        5,
    )

    sh_get_store = shell32.SHGetPropertyStoreForWindow
    sh_get_store.argtypes = [wintypes.HWND, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    sh_get_store.restype = ctypes.c_long

    prop_clear = ole32.PropVariantClear
    prop_clear.argtypes = [ctypes.POINTER(_PROPVARIANT)]
    prop_clear.restype = ctypes.c_long

    get_value_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)
    )
    release_proto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)

    active_ids = set()

    def _on_window(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        store_ptr = ctypes.c_void_p()
        hr = sh_get_store(hwnd, ctypes.byref(iid_prop_store), ctypes.byref(store_ptr))
        if hr == 0 and store_ptr.value:
            try:
                vtable = ctypes.cast(store_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                get_value = get_value_proto(vtable[5])  # IPropertyStore::GetValue
                release = release_proto(vtable[2])      # IUnknown::Release
                pv = _PROPVARIANT()
                try:
                    if get_value(store_ptr, ctypes.byref(pkey_aumid), ctypes.byref(pv)) == 0:
                        if pv.vt == 31 and pv.ptr_val:  # VT_LPWSTR
                            val = ctypes.wstring_at(pv.ptr_val).strip().lower()
                            if val:
                                active_ids.add(val)
                finally:
                    prop_clear(ctypes.byref(pv))
                    release(store_ptr)
            except Exception:
                pass
        return True

    cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    try:
        user32.EnumWindows(cb_type(_on_window), 0)
    except Exception:
        pass
    return frozenset(active_ids)


def is_target_running(target, running_exes, cached_exec_name="", *, app_id="", running_app_ids=frozenset()):
    """Check whether a favorite/shortcut target currently has a running process or active window."""
    clean_app_id = (app_id or "").strip().lower()
    if clean_app_id and running_app_ids:
        return clean_app_id in running_app_ids
    if not running_exes:
        return False
    exe = (cached_exec_name or "").strip().lower()
    if not exe:
        exe = resolve_exec_name(target)
    if not exe:
        return False
    return exe in running_exes


# ---- Windows Desktop & Taskbar Drifting Galaxy Discovery ----

def _get_windows_special_folder(csidl):
    if os.name != "nt":
        return None
    buf = ctypes.create_unicode_buffer(260)
    try:
        res = ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf)
        if res == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return None


def _build_drifting_item_from_path(entry, source, chrome_profiles):
    full = normalize_target(str(entry))
    kind = infer_target_kind(full)
    name = default_target_name(full)
    exec_name = ""
    args = ""
    icon_path = ""
    app_id = ""

    if entry.suffix.lower() == ".lnk":
        lnk = parse_lnk_info(full)
        exec_name = lnk["exec_name"]
        icon_path = lnk["icon_path"]
        app_id = lnk["app_id"]
        profile_dir = extract_profile_dir(lnk["arguments"])
        if profile_dir and exec_name == "chrome.exe":
            prof = chrome_profiles.get(profile_dir)
            if prof:
                if name.lower() in ("google chrome", "chrome"):
                    name = f"Chrome · {prof['display_name']}"
                if not icon_path and prof["icon_path"]:
                    icon_path = prof["icon_path"]
            elif name.lower() in ("google chrome", "chrome"):
                name = f"Chrome · {profile_dir}"
    else:
        exec_name = resolve_exec_name(full)

    return DriftingItem(
        name=name,
        target=full,
        kind=kind,
        source=source,
        exec_name=exec_name,
        args=args,
        icon_path=icon_path,
        app_id=app_id,
    )


def _scan_directory_items(dirs, source, *, only_shortcuts=False, recursive=False, limit=60, chrome_profiles=None):
    items = []
    seen = set()
    skip_names = {"desktop.ini", "thumbs.db"}
    chrome_profiles = chrome_profiles if chrome_profiles is not None else load_chrome_profiles()

    for folder in dirs:
        if folder is None or not folder.is_dir():
            continue
        try:
            iterator = folder.rglob("*") if recursive else folder.iterdir()
            entries = sorted(
                (p for p in iterator if not (recursive and p.is_dir())),
                key=lambda p: (not p.suffix.lower() == ".lnk", p.name.casefold()),
            )
        except OSError:
            continue
        for entry in entries:
            name_low = entry.name.lower()
            if name_low in skip_names or name_low.startswith("~$") or name_low.startswith("."):
                continue
            if only_shortcuts and entry.suffix.lower() not in (".lnk", ".url", ".appref-ms"):
                continue
            full = normalize_target(str(entry))
            key = target_key(full)
            if key in seen:
                continue
            seen.add(key)
            items.append(_build_drifting_item_from_path(entry, source, chrome_profiles))
            if len(items) >= limit:
                return items
    return items


def scan_desktop_shortcuts(limit=60):
    """Non-destructively scan Windows user & public Desktop shortcuts/items."""
    dirs = []
    user_desktop = _get_windows_special_folder(0x0010)  # CSIDL_DESKTOPDIRECTORY
    if user_desktop is None:
        user_desktop = Path.home() / "Desktop"
    dirs.append(user_desktop)
    public_desktop = _get_windows_special_folder(0x0019)  # CSIDL_COMMON_DESKTOPDIRECTORY
    if public_desktop is None:
        public_desktop = Path("C:/Users/Public/Desktop")
    if public_desktop != user_desktop:
        dirs.append(public_desktop)
    return _scan_directory_items(dirs, "desktop", only_shortcuts=False, recursive=False, limit=limit)


def _natural_sort_key(text):
    parts = re.split(r"(\d+)", str(text or "").casefold())
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts)


def _lookup_chrome_profile_aumids():
    """Silently inspect ImplicitAppShortcuts solely to map Chrome profile dirs -> AppUserModelID for running detection."""
    mapping = {}
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return mapping
    implicit_dir = Path(appdata) / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "ImplicitAppShortcuts"
    if not implicit_dir.is_dir():
        return mapping
    try:
        for entry in implicit_dir.rglob("*.lnk"):
            lnk = parse_lnk_info(str(entry))
            if lnk["exec_name"] != "chrome.exe" or not lnk["app_id"]:
                continue
            pdir = extract_profile_dir(lnk["arguments"])
            if pdir:
                mapping[pdir.casefold()] = lnk["app_id"]
    except OSError:
        pass
    return mapping


def scan_taskbar_shortcuts(limit=48):
    """Non-destructively scan ONLY real Windows Taskbar pinned shortcuts (User Pinned\\TaskBar)."""
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return []
    taskbar_dir = Path(appdata) / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar"
    return _scan_directory_items(
        [taskbar_dir], "taskbar",
        only_shortcuts=True, recursive=False, limit=limit,
    )


def scan_chrome_profiles(limit=None):
    """Scan ALL local Chrome profiles, sorted cleanly (Default first, then natural name order)."""
    chrome_profiles = load_chrome_profiles()
    if not chrome_profiles:
        return []
    aumid_map = _lookup_chrome_profile_aumids()

    ordered = sorted(
        chrome_profiles.values(),
        key=lambda prof: (
            0 if prof["dir_name"].casefold() == "default" else 1,
            _natural_sort_key(prof["display_name"]),
            _natural_sort_key(prof["dir_name"]),
        ),
    )

    selected = ordered if limit is None else ordered[:limit]
    items = []
    for prof in selected:
        chrome_exe = prof.get("chrome_exe")
        if not chrome_exe:
            continue
        dir_name = prof["dir_name"]
        arg_str = f'--profile-directory="{dir_name}"'
        app_id = aumid_map.get(dir_name.casefold(), "")
        if not app_id and dir_name.casefold() == "default":
            app_id = "Chrome"
        items.append(DriftingItem(
            name=prof["display_name"],
            target=chrome_exe,
            kind="app",
            source="chrome",
            exec_name="chrome.exe",
            args=arg_str,
            icon_path=prof.get("icon_path") or "",
            app_id=app_id,
        ))
    return items


# ---- 100% Detached Process Launching ----

def _split_windows_args(arg_str):
    """Split a Windows command-line argument string using shell32.CommandLineToArgvW.

    Correctly turns `--profile-directory="Profile 1"` into `['--profile-directory=Profile 1']`
    while preserving Windows backslashes in file paths.
    """
    text = str(arg_str or "").strip()
    if not text:
        return []
    if os.name == "nt":
        try:
            shell32 = ctypes.windll.shell32
            kernel32 = ctypes.windll.kernel32
            shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
            shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            argc = ctypes.c_int(0)
            # CommandLineToArgvW parses argv[0] as the executable, not as a
            # normal argument. Supply one so a quoted Chrome profile stays intact.
            argv = shell32.CommandLineToArgvW("launcher.exe " + text, ctypes.byref(argc))
            if argv:
                try:
                    return [argv[i] for i in range(1, argc.value)]
                finally:
                    kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
        except Exception:
            pass
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return [text]


def launch_detached_ex(target, args=""):
    """Launch a file, folder, shortcut, application, or URL completely detached.

    Returns (ok: bool, detail: str). Exiting or killing the floating ball will NEVER close
    any launched software.
    """
    text = normalize_target(target)
    arg_str = str(args or "").strip()
    if not text:
        return False, "目标路径为空"
    if os.name == "nt":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        is_url = text.lower().startswith(("http://", "https://"))
        p = None if is_url else Path(text)
        if p is not None:
            try:
                p.stat()
            except FileNotFoundError:
                return False, f"目标不存在：{text}"
            except (OSError, ValueError) as exc:
                return False, str(exc)

        workdir = None
        if p is not None:
            try:
                workdir = str(p if p.is_dir() else p.parent)
            except OSError:
                workdir = None

        # Pass explicit arguments directly only to executables. Let Windows
        # resolve shortcuts, folders, files and URLs using their associations.
        if arg_str and p is not None and p.suffix.casefold() == ".exe":
            cmd = [text, *_split_windows_args(arg_str)]
            base_kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
                "cwd": workdir,
            }
            for flags in (CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP):
                try:
                    subprocess.Popen(cmd, creationflags=flags, **base_kwargs)
                    return True, ""
                except PermissionError as exc:
                    # A denied launch (including the app's offline policy)
                    # must not be retried through another Windows entry point.
                    if getattr(exc, "winerror", None) == 5 and flags & CREATE_BREAKAWAY_FROM_JOB:
                        continue
                    return False, str(exc)
                except OSError:
                    continue
                except ValueError as exc:
                    return False, str(exc)
        try:
            options = {}
            if p is not None:
                if workdir:
                    options["cwd"] = workdir
                if arg_str:
                    options["arguments"] = arg_str
            os.startfile(text, "open", **options)
            return True, ""
        except (OSError, ValueError) as exc:
            # Starting explorer.exe is not proof the requested target opened.
            return False, str(exc) or "启动失败"

    try:
        ok = QtGui.QDesktopServices.openUrl(
            QtCore.QUrl(text) if text.lower().startswith(("http://", "https://")) else QtCore.QUrl.fromLocalFile(text)
        )
        return bool(ok), ("" if ok else "系统无法打开目标")
    except Exception as exc:
        return False, str(exc)


def launch_detached(target, args=""):
    """Launch a file, folder, shortcut, application, or URL completely detached from our process tree."""
    ok, _ = launch_detached_ex(target, args)
    return ok


def open_target_location(target):
    """Reveal a local file/shortcut in Windows Explorer completely detached."""
    text = normalize_target(target)
    if not text or text.lower().startswith(("http://", "https://")):
        return False
    p = Path(text)
    if os.name == "nt":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        CREATE_BREAKAWAY_FROM_JOB = 0x01000000
        arg = f"/select,{text}" if p.exists() else str(p.parent)
        cmd = ["explorer.exe", arg]
        for flags in (CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB,
                      CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS):
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                )
                return True
            except OSError:
                continue
    return launch_detached(str(p.parent))


# ---- Favorites Store ----

class GalaxyFavoritesStore:
    """In-memory collection of favorite items across the 3 concentric galaxy orbits."""

    def __init__(self, rows=None):
        self.items = []
        if rows:
            self.load_rows(rows)

    def load_rows(self, rows):
        parsed = []
        seen_ids = set()
        seen_targets = set()
        for row in rows or ():
            item = FavoriteItem.from_dict(row)
            if item is None:
                continue
            tk = target_key(item.target, item.args)
            if tk in seen_targets:
                continue
            while item.id in seen_ids:
                item.id = uuid4().hex[:12]
            seen_ids.add(item.id)
            seen_targets.add(tk)
            parsed.append(item)
        self.items = parsed
        self._normalize_orders()

    def to_rows(self):
        self._normalize_orders()
        return [item.to_dict() for item in self.items]

    def _normalize_orders(self):
        """Ensure every favorite has a unique, valid fixed slot on its orbit without shifting already-placed items."""
        for orbit_idx in range(ORBIT_COUNT):
            cap = orbit_slot_count(orbit_idx)
            group = [it for it in self.items if it.orbit == orbit_idx]
            used = set()
            unassigned = []
            # Keep valid, non-colliding explicit slots locked in place
            for it in group:
                if isinstance(it.slot, int) and 0 <= it.slot < cap and it.slot not in used:
                    used.add(it.slot)
                    it.order = it.slot
                else:
                    unassigned.append(it)
            unassigned.sort(key=lambda it: it.order)
            free_slots = [s for s in range(cap) if s not in used]
            for it in unassigned:
                if free_slots:
                    s = free_slots.pop(0)
                    it.slot = s
                    it.order = s
                    used.add(s)
                else:
                    # Overflow fallback if legacy data had > capacity items
                    it.slot = len(used)
                    it.order = it.slot
                    used.add(it.slot)

    def items_in_orbit(self, orbit_index):
        group = [it for it in self.items if it.orbit == orbit_index]
        group.sort(key=lambda it: (it.slot if it.slot >= 0 else 9999, it.order))
        return group

    def item_at_slot(self, orbit_index, slot_index):
        for it in self.items:
            if it.orbit == orbit_index and it.slot == slot_index:
                return it
        return None

    def first_free_slot(self, orbit_index, preferred_slot=None):
        orbit_index = max(0, min(ORBIT_COUNT - 1, int(orbit_index)))
        cap = orbit_slot_count(orbit_index)
        used = {it.slot for it in self.items if it.orbit == orbit_index and 0 <= it.slot < cap}
        free = [s for s in range(cap) if s not in used]
        if not free:
            return None
        if preferred_slot is not None:
            try:
                pref = int(preferred_slot) % cap
            except (TypeError, ValueError):
                pref = None
            if pref is not None:
                if pref in free:
                    return pref
                return min(free, key=lambda s: min(abs(s - pref), cap - abs(s - pref)))
        return free[0]

    def get(self, item_id):
        for it in self.items:
            if it.id == item_id:
                return it
        return None

    def find_by_target(self, target, args=""):
        tk = target_key(target, args)
        for it in self.items:
            if target_key(it.target, it.args) == tk:
                return it
        return None

    def has_target(self, target, args=""):
        return self.find_by_target(target, args) is not None

    def add_target(self, target, orbit=0, *, name=None, args="", icon_path="", app_id="", slot=None):
        clean = normalize_target(target)
        if not clean:
            return None, False
        clean_args = str(args or "").strip()
        clean_icon = str(icon_path or "").strip()
        clean_app_id = str(app_id or "").strip()
        orbit = max(0, min(ORBIT_COUNT - 1, int(orbit)))

        if Path(clean).suffix.lower() == ".lnk":
            lnk = parse_lnk_info(clean)
            if not clean_icon:
                clean_icon = lnk["icon_path"]
            if not clean_app_id:
                clean_app_id = lnk["app_id"]
            exec_name = lnk["exec_name"]
        else:
            exec_name = resolve_exec_name(clean)

        existing = self.find_by_target(clean, clean_args)
        if existing is not None:
            if name and name.strip():
                existing.name = name.strip()
            if clean_icon:
                existing.icon_path = clean_icon
            if clean_app_id:
                existing.app_id = clean_app_id
            if slot is not None or existing.orbit != orbit:
                moved = self.move_item(existing.id, orbit, slot=slot)
                return existing, moved
            return existing, False

        chosen_orbit = orbit
        chosen_slot = self.first_free_slot(chosen_orbit, preferred_slot=slot)
        if chosen_slot is None:
            # If target orbit is full and no explicit slot was forced, try another orbit with room
            if slot is None:
                for alt_orbit in range(ORBIT_COUNT):
                    alt_slot = self.first_free_slot(alt_orbit)
                    if alt_slot is not None:
                        chosen_orbit = alt_orbit
                        chosen_slot = alt_slot
                        break
            if chosen_slot is None:
                return None, False

        item = FavoriteItem(
            id=uuid4().hex[:12],
            name=(name.strip() if name and name.strip() else default_target_name(clean)),
            target=clean,
            kind=infer_target_kind(clean),
            orbit=chosen_orbit,
            order=chosen_slot,
            slot=chosen_slot,
            exec_name=exec_name,
            args=clean_args,
            icon_path=clean_icon,
            app_id=clean_app_id,
        )
        self.items.append(item)
        return item, True

    def move_item(self, item_id, new_orbit, slot=None):
        item = self.get(item_id)
        if item is None:
            return False
        new_orbit = max(0, min(ORBIT_COUNT - 1, int(new_orbit)))
        cap = orbit_slot_count(new_orbit)

        if slot is not None:
            try:
                target_slot = max(0, min(cap - 1, int(slot)))
            except (TypeError, ValueError):
                target_slot = None
        else:
            target_slot = None

        if target_slot is not None:
            if item.orbit == new_orbit and item.slot == target_slot:
                return False
            occupant = self.item_at_slot(new_orbit, target_slot)
            if occupant is not None and occupant.id != item.id:
                # Swap slots cleanly so no other items shift
                old_orbit, old_slot = item.orbit, item.slot
                item.orbit = new_orbit
                item.slot = target_slot
                item.order = target_slot
                occupant.orbit = old_orbit
                occupant.slot = old_slot
                occupant.order = old_slot
                return True
            item.orbit = new_orbit
            item.slot = target_slot
            item.order = target_slot
            return True

        if item.orbit == new_orbit:
            return False
        free_slot = self.first_free_slot(new_orbit)
        if free_slot is None:
            return False
        item.orbit = new_orbit
        item.slot = free_slot
        item.order = free_slot
        return True

    def rename_item(self, item_id, new_name):
        item = self.get(item_id)
        text = str(new_name or "").strip()
        if item is None or not text or item.name == text:
            return False
        item.name = text
        return True

    def remove_item(self, item_id):
        before = len(self.items)
        self.items = [it for it in self.items if it.id != item_id]
        return len(self.items) != before


# ---- Cached Icon Provider ----

_ICON_PROVIDER = None
_ICON_PIXMAP_CACHE = {}


def _provider():
    global _ICON_PROVIDER
    if _ICON_PROVIDER is None:
        _ICON_PROVIDER = QtWidgets.QFileIconProvider()
    return _ICON_PROVIDER


def _make_url_pixmap(size):
    pm = QtGui.QPixmap(size, size)
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    c = size / 2.0
    r = size * 0.38
    p.setPen(QtGui.QPen(QtGui.QColor("#7CE8FF"), 1.6))
    p.setBrush(QtGui.QColor("#1A38BDF8"))
    p.drawEllipse(QtCore.QPointF(c, c), r, r)
    p.drawEllipse(QtCore.QPointF(c, c), r * 0.48, r)
    p.drawLine(QtCore.QPointF(c - r, c), QtCore.QPointF(c + r, c))
    p.end()
    return pm


def get_target_icon_pixmap(target, kind="file", size=28, icon_path=""):
    """Return a cached QPixmap icon, preferring explicit .ico/.png paths (e.g. Chrome Profile badges)."""
    clean_icon = str(icon_path or "").strip()
    key = (target_key(target), clean_icon.casefold(), kind, int(size))
    cached = _ICON_PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached
    pm = None
    if clean_icon and Path(clean_icon).is_file():
        try:
            ic = QtGui.QIcon(clean_icon)
            if not ic.isNull():
                pm = ic.pixmap(size, size)
        except Exception:
            pm = None
    if (pm is None or pm.isNull()) and (kind == "url" or str(target).lower().startswith(("http://", "https://"))):
        pm = _make_url_pixmap(size)
    if pm is None or pm.isNull():
        try:
            info = QtCore.QFileInfo(str(target))
            icon = _provider().icon(info)
            if not icon.isNull():
                pm = icon.pixmap(size, size)
        except Exception:
            pm = None
    if pm is None or pm.isNull():
        pm = _make_url_pixmap(size)
    if len(_ICON_PIXMAP_CACHE) > 256:
        _ICON_PIXMAP_CACHE.clear()
    _ICON_PIXMAP_CACHE[key] = pm
    return pm
