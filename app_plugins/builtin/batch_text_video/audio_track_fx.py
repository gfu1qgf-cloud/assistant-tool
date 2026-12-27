"""Per-track Fairlight-style Compressor & 4-Band Parametric EQ with cross-project shared presets."""
import copy
import math
import threading
import uuid
from pathlib import Path

from app_paths import DATA_ROOT as APP_ROOT
from model.AppDataStorage import data_directory, data_file

TRACK_IDS = ("voice", "music", "original")
PRESET_FILENAME = "audio_track_presets.json"
_PRESET_LOCK = threading.RLock()

BAND_TYPES = (
    ("highpass", "高通低切"),
    ("lowshelf", "低架"),
    ("peaking", "峰值"),
    ("highshelf", "高架"),
    ("lowpass", "低通高切"),
)
BAND_TYPE_KEYS = {k for k, _ in BAND_TYPES}

DEFAULT_COMP = {
    "enabled": False,
    "threshold_db": -18.0,
    "ratio": 3.0,
    "attack_ms": 15.0,
    "release_ms": 120.0,
    "knee_db": 3.0,
    "makeup_db": 2.0,
}

DEFAULT_EQ_BANDS = (
    {"enabled": True, "type": "highpass", "freq": 80.0, "gain": 0.0, "q": 0.71},
    {"enabled": True, "type": "peaking", "freq": 280.0, "gain": 0.0, "q": 1.2},
    {"enabled": True, "type": "peaking", "freq": 2800.0, "gain": 0.0, "q": 1.2},
    {"enabled": True, "type": "highshelf", "freq": 8500.0, "gain": 0.0, "q": 0.71},
)


def default_track_fx():
    return {
        "comp": copy.deepcopy(DEFAULT_COMP),
        "eq": {
            "enabled": False,
            "bands": [dict(band) for band in DEFAULT_EQ_BANDS],
        },
    }


def default_all_tracks_fx():
    return {track_id: default_track_fx() for track_id in TRACK_IDS}


def new_extra_track(index=1, name="", path=""):
    return {
        "id": f"trk_{uuid.uuid4().hex[:8]}",
        "name": str(name or f"自定义音轨 {index}").strip() or f"自定义音轨 {index}",
        "enabled": True,
        "path": str(path or "").strip(),
        "volume": 100,
        "start_seconds": 0.0,
        "loop": True,
        "fade_seconds": 0.2,
        "fx": default_track_fx(),
    }


DEFAULTS = {
    "audio_track_fx": default_all_tracks_fx(),
    "extra_audio_tracks": [],
}


BUILTIN_PRESETS = (
    {
        "id": "builtin:voice_broadcast",
        "name": "内置 · 播音人声（饱满清晰）",
        "builtin": True,
        "fx": {
            "comp": {
                "enabled": True,
                "threshold_db": -18.0,
                "ratio": 3.5,
                "attack_ms": 12.0,
                "release_ms": 110.0,
                "knee_db": 3.0,
                "makeup_db": 3.0,
            },
            "eq": {
                "enabled": True,
                "bands": [
                    {"enabled": True, "type": "highpass", "freq": 80.0, "gain": 0.0, "q": 0.71},
                    {"enabled": True, "type": "peaking", "freq": 250.0, "gain": -2.5, "q": 1.3},
                    {"enabled": True, "type": "peaking", "freq": 3200.0, "gain": 2.5, "q": 1.2},
                    {"enabled": True, "type": "highshelf", "freq": 10000.0, "gain": 1.5, "q": 0.71},
                ],
            },
        },
    },
    {
        "id": "builtin:voice_warm_prayer",
        "name": "内置 · 祈祷旁白（温暖柔和）",
        "builtin": True,
        "fx": {
            "comp": {
                "enabled": True,
                "threshold_db": -20.0,
                "ratio": 2.5,
                "attack_ms": 20.0,
                "release_ms": 180.0,
                "knee_db": 4.0,
                "makeup_db": 2.0,
            },
            "eq": {
                "enabled": True,
                "bands": [
                    {"enabled": True, "type": "highpass", "freq": 75.0, "gain": 0.0, "q": 0.71},
                    {"enabled": True, "type": "peaking", "freq": 220.0, "gain": 1.5, "q": 1.0},
                    {"enabled": True, "type": "peaking", "freq": 2600.0, "gain": 1.0, "q": 1.1},
                    {"enabled": True, "type": "highshelf", "freq": 8500.0, "gain": -1.5, "q": 0.71},
                ],
            },
        },
    },
    {
        "id": "builtin:voice_demud_bright",
        "name": "内置 · 人声去闷（通透明亮）",
        "builtin": True,
        "fx": {
            "comp": {
                "enabled": True,
                "threshold_db": -16.0,
                "ratio": 3.0,
                "attack_ms": 14.0,
                "release_ms": 120.0,
                "knee_db": 3.0,
                "makeup_db": 2.5,
            },
            "eq": {
                "enabled": True,
                "bands": [
                    {"enabled": True, "type": "highpass", "freq": 100.0, "gain": 0.0, "q": 0.71},
                    {"enabled": True, "type": "peaking", "freq": 320.0, "gain": -4.0, "q": 1.4},
                    {"enabled": True, "type": "peaking", "freq": 3800.0, "gain": 3.0, "q": 1.2},
                    {"enabled": True, "type": "highshelf", "freq": 10000.0, "gain": 2.0, "q": 0.71},
                ],
            },
        },
    },
    {
        "id": "builtin:voice_punchy_radio",
        "name": "内置 · 广播重压（贴耳有力）",
        "builtin": True,
        "fx": {
            "comp": {
                "enabled": True,
                "threshold_db": -22.0,
                "ratio": 5.0,
                "attack_ms": 8.0,
                "release_ms": 90.0,
                "knee_db": 2.0,
                "makeup_db": 5.0,
            },
            "eq": {
                "enabled": True,
                "bands": [
                    {"enabled": True, "type": "highpass", "freq": 90.0, "gain": 0.0, "q": 0.71},
                    {"enabled": True, "type": "peaking", "freq": 180.0, "gain": 1.5, "q": 1.1},
                    {"enabled": True, "type": "peaking", "freq": 3000.0, "gain": 3.0, "q": 1.3},
                    {"enabled": True, "type": "highshelf", "freq": 9000.0, "gain": 1.5, "q": 0.71},
                ],
            },
        },
    },
    {
        "id": "builtin:music_soft_bed",
        "name": "内置 · 背景音乐（柔和退让）",
        "builtin": True,
        "fx": {
            "comp": {
                "enabled": True,
                "threshold_db": -16.0,
                "ratio": 2.0,
                "attack_ms": 25.0,
                "release_ms": 220.0,
                "knee_db": 4.0,
                "makeup_db": 0.0,
            },
            "eq": {
                "enabled": True,
                "bands": [
                    {"enabled": True, "type": "highpass", "freq": 60.0, "gain": 0.0, "q": 0.71},
                    {"enabled": True, "type": "peaking", "freq": 300.0, "gain": -1.5, "q": 1.0},
                    {"enabled": True, "type": "peaking", "freq": 2000.0, "gain": -4.0, "q": 1.0},
                    {"enabled": True, "type": "highshelf", "freq": 9000.0, "gain": -2.5, "q": 0.71},
                ],
            },
        },
    },
    {
        "id": "builtin:original_clean",
        "name": "内置 · 背景原声（清淤收敛）",
        "builtin": True,
        "fx": {
            "comp": {
                "enabled": True,
                "threshold_db": -20.0,
                "ratio": 3.0,
                "attack_ms": 15.0,
                "release_ms": 150.0,
                "knee_db": 3.0,
                "makeup_db": 1.5,
            },
            "eq": {
                "enabled": True,
                "bands": [
                    {"enabled": True, "type": "highpass", "freq": 110.0, "gain": 0.0, "q": 0.71},
                    {"enabled": True, "type": "peaking", "freq": 400.0, "gain": -2.0, "q": 1.2},
                    {"enabled": True, "type": "peaking", "freq": 2500.0, "gain": 1.0, "q": 1.2},
                    {"enabled": True, "type": "lowpass", "freq": 9000.0, "gain": 0.0, "q": 0.71},
                ],
            },
        },
    },
)


def _clamp_float(value, default, low, high):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(num):
        return float(default)
    return max(float(low), min(float(high), num))


def normalize_track_fx(raw):
    base = default_track_fx()
    if not isinstance(raw, dict):
        return base

    comp_raw = raw.get("comp")
    if isinstance(comp_raw, dict):
        base["comp"] = {
            "enabled": bool(comp_raw.get("enabled", False)),
            "threshold_db": _clamp_float(comp_raw.get("threshold_db"), DEFAULT_COMP["threshold_db"], -60.0, 0.0),
            "ratio": _clamp_float(comp_raw.get("ratio"), DEFAULT_COMP["ratio"], 1.0, 20.0),
            "attack_ms": _clamp_float(comp_raw.get("attack_ms"), DEFAULT_COMP["attack_ms"], 0.5, 200.0),
            "release_ms": _clamp_float(comp_raw.get("release_ms"), DEFAULT_COMP["release_ms"], 10.0, 2000.0),
            "knee_db": _clamp_float(comp_raw.get("knee_db"), DEFAULT_COMP["knee_db"], 0.0, 8.0),
            "makeup_db": _clamp_float(comp_raw.get("makeup_db"), DEFAULT_COMP["makeup_db"], 0.0, 24.0),
        }

    eq_raw = raw.get("eq")
    if isinstance(eq_raw, dict):
        bands_raw = eq_raw.get("bands")
        bands = []
        for idx, default_band in enumerate(DEFAULT_EQ_BANDS):
            item = bands_raw[idx] if isinstance(bands_raw, list) and idx < len(bands_raw) and isinstance(bands_raw[idx], dict) else {}
            btype = str(item.get("type", default_band["type"]))
            if btype not in BAND_TYPE_KEYS:
                btype = default_band["type"]
            bands.append({
                "enabled": bool(item.get("enabled", default_band["enabled"])),
                "type": btype,
                "freq": _clamp_float(item.get("freq"), default_band["freq"], 20.0, 20000.0),
                "gain": _clamp_float(item.get("gain"), default_band["gain"], -18.0, 18.0),
                "q": _clamp_float(item.get("q"), default_band["q"], 0.3, 8.0),
            })
        base["eq"] = {
            "enabled": bool(eq_raw.get("enabled", False)),
            "bands": bands,
        }
    return base


def normalize_extra_tracks(raw_list):
    if not isinstance(raw_list, list):
        return []
    result = []
    seen = set()
    for idx, item in enumerate(raw_list, 1):
        if not isinstance(item, dict):
            continue
        tid = str(item.get("id") or f"trk_{uuid.uuid4().hex[:8]}").strip()
        if not tid or tid in seen or tid in TRACK_IDS:
            tid = f"trk_{uuid.uuid4().hex[:8]}"
        seen.add(tid)
        name = str(item.get("name") or f"自定义音轨 {idx}").strip() or f"自定义音轨 {idx}"
        vol = int(round(_clamp_float(item.get("volume"), 100, 0, 200)))
        start_s = round(_clamp_float(item.get("start_seconds"), 0.0, 0.0, 3600.0), 3)
        fade_s = round(_clamp_float(item.get("fade_seconds"), 0.2, 0.0, 5.0), 3)
        result.append({
            "id": tid,
            "name": name,
            "enabled": bool(item.get("enabled", True)),
            "path": str(item.get("path") or "").strip(),
            "volume": vol,
            "start_seconds": start_s,
            "loop": bool(item.get("loop", True)),
            "fade_seconds": fade_s,
            "fx": normalize_track_fx(item.get("fx")),
        })
    return result


def normalized(settings):
    raw = settings.get("audio_track_fx") if isinstance(settings, dict) else None
    result = {}
    for track_id in TRACK_IDS:
        track_raw = raw.get(track_id) if isinstance(raw, dict) else None
        result[track_id] = normalize_track_fx(track_raw)
    raw_extra = settings.get("extra_audio_tracks") if isinstance(settings, dict) else []
    return {
        "audio_track_fx": result,
        "extra_audio_tracks": normalize_extra_tracks(raw_extra),
    }


def track_fx_for(settings, track_id):
    all_fx = normalized(settings)["audio_track_fx"]
    return all_fx.get(track_id, default_track_fx())


def fx_active_flags(fx):
    fx = normalize_track_fx(fx)
    comp_on = bool(fx["comp"]["enabled"])
    eq_on = bool(fx["eq"]["enabled"]) and any(
        band["enabled"] and (band["type"] in ("highpass", "lowpass") or abs(band["gain"]) >= 0.05)
        for band in fx["eq"]["bands"]
    )
    return comp_on, eq_on


def track_fx_active_flags(settings, track_id):
    return fx_active_flags(track_fx_for(settings, track_id))


def track_filter_chain_from_fx(fx):
    """Build FFmpeg audio filter list from one track's FX dict (EQ first, then Compressor)."""
    fx = normalize_track_fx(fx)
    filters = []

    eq = fx["eq"]
    if eq["enabled"]:
        for band in eq["bands"]:
            if not band["enabled"]:
                continue
            btype = band["type"]
            freq = band["freq"]
            gain = band["gain"]
            q = band["q"]
            if btype == "highpass":
                filters.append(f"highpass=f={freq:.2f}:t=q:w={q:.3f}")
            elif btype == "lowpass":
                filters.append(f"lowpass=f={freq:.2f}:t=q:w={q:.3f}")
            elif btype == "lowshelf":
                if abs(gain) >= 0.05:
                    filters.append(f"lowshelf=f={freq:.2f}:t=q:w={q:.3f}:g={gain:.2f}")
            elif btype == "highshelf":
                if abs(gain) >= 0.05:
                    filters.append(f"highshelf=f={freq:.2f}:t=q:w={q:.3f}:g={gain:.2f}")
            elif btype == "peaking":
                if abs(gain) >= 0.05:
                    filters.append(f"equalizer=f={freq:.2f}:t=q:w={q:.3f}:g={gain:.2f}")

    comp = fx["comp"]
    if comp["enabled"]:
        threshold_lin = max(0.000976563, min(1.0, math.pow(10.0, comp["threshold_db"] / 20.0)))
        knee_lin = max(1.0, min(8.0, math.pow(10.0, comp["knee_db"] / 20.0)))
        makeup_lin = max(1.0, min(64.0, math.pow(10.0, comp["makeup_db"] / 20.0)))
        filters.append(
            f"acompressor=threshold={threshold_lin:.6f}:ratio={comp['ratio']:.3f}:"
            f"attack={comp['attack_ms']:.2f}:release={comp['release_ms']:.2f}:"
            f"knee={knee_lin:.4f}:makeup={makeup_lin:.4f}:detection=rms:link=average"
        )

    return filters


def track_filter_chain(settings, track_id):
    """Build FFmpeg audio filter list for one core track (EQ first, then Compressor)."""
    return track_filter_chain_from_fx(track_fx_for(settings, track_id))


def biquad_response_db(bands, freqs_hz, sample_rate=48000.0):
    """Evaluate exact RBJ biquad magnitude response (dB) across frequencies for live EQ plotting."""
    totals = [0.0] * len(freqs_hz)
    for band in bands:
        if not band.get("enabled"):
            continue
        btype = band.get("type", "peaking")
        f0 = max(10.0, min(sample_rate * 0.48, float(band.get("freq", 1000.0))))
        q = max(0.1, float(band.get("q", 1.0)))
        gain_db = float(band.get("gain", 0.0))
        if btype in ("peaking", "lowshelf", "highshelf") and abs(gain_db) < 1e-3:
            continue

        w0 = 2.0 * math.pi * f0 / sample_rate
        cos_w0 = math.cos(w0)
        sin_w0 = math.sin(w0)
        alpha = sin_w0 / (2.0 * q)
        a_amp = math.pow(10.0, gain_db / 40.0)

        if btype == "peaking":
            b0 = 1.0 + alpha * a_amp
            b1 = -2.0 * cos_w0
            b2 = 1.0 - alpha * a_amp
            a0 = 1.0 + alpha / a_amp
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha / a_amp
        elif btype == "lowshelf":
            two_sqrt_a_alpha = 2.0 * math.sqrt(a_amp) * alpha
            b0 = a_amp * ((a_amp + 1.0) - (a_amp - 1.0) * cos_w0 + two_sqrt_a_alpha)
            b1 = 2.0 * a_amp * ((a_amp - 1.0) - (a_amp + 1.0) * cos_w0)
            b2 = a_amp * ((a_amp + 1.0) - (a_amp - 1.0) * cos_w0 - two_sqrt_a_alpha)
            a0 = (a_amp + 1.0) + (a_amp - 1.0) * cos_w0 + two_sqrt_a_alpha
            a1 = -2.0 * ((a_amp - 1.0) + (a_amp + 1.0) * cos_w0)
            a2 = (a_amp + 1.0) + (a_amp - 1.0) * cos_w0 - two_sqrt_a_alpha
        elif btype == "highshelf":
            two_sqrt_a_alpha = 2.0 * math.sqrt(a_amp) * alpha
            b0 = a_amp * ((a_amp + 1.0) + (a_amp - 1.0) * cos_w0 + two_sqrt_a_alpha)
            b1 = -2.0 * a_amp * ((a_amp - 1.0) + (a_amp + 1.0) * cos_w0)
            b2 = a_amp * ((a_amp + 1.0) + (a_amp - 1.0) * cos_w0 - two_sqrt_a_alpha)
            a0 = (a_amp + 1.0) - (a_amp - 1.0) * cos_w0 + two_sqrt_a_alpha
            a1 = 2.0 * ((a_amp - 1.0) - (a_amp + 1.0) * cos_w0)
            a2 = (a_amp + 1.0) - (a_amp - 1.0) * cos_w0 - two_sqrt_a_alpha
        elif btype == "highpass":
            b0 = (1.0 + cos_w0) * 0.5
            b1 = -(1.0 + cos_w0)
            b2 = (1.0 + cos_w0) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha
        elif btype == "lowpass":
            b0 = (1.0 - cos_w0) * 0.5
            b1 = 1.0 - cos_w0
            b2 = (1.0 - cos_w0) * 0.5
            a0 = 1.0 + alpha
            a1 = -2.0 * cos_w0
            a2 = 1.0 - alpha
        else:
            continue

        b0 /= a0
        b1 /= a0
        b2 /= a0
        a1 /= a0
        a2 /= a0

        for i, freq in enumerate(freqs_hz):
            w = 2.0 * math.pi * freq / sample_rate
            c1 = math.cos(w)
            s1 = math.sin(w)
            c2 = math.cos(2.0 * w)
            s2 = math.sin(2.0 * w)
            num_r = b0 + b1 * c1 + b2 * c2
            num_i = -(b1 * s1 + b2 * s2)
            den_r = 1.0 + a1 * c1 + a2 * c2
            den_i = -(a1 * s1 + a2 * s2)
            mag2 = (num_r * num_r + num_i * num_i) / max(1e-18, den_r * den_r + den_i * den_i)
            totals[i] += 10.0 * math.log10(max(1e-12, mag2))
    return totals


def compressor_transfer_db(input_db, comp):
    """Soft-knee compressor transfer function (output dB for a given input dB)."""
    thresh = float(comp.get("threshold_db", -18.0))
    ratio = max(1.0, float(comp.get("ratio", 3.0)))
    knee = max(0.0, float(comp.get("knee_db", 3.0)))
    makeup = float(comp.get("makeup_db", 0.0))

    if not comp.get("enabled"):
        return input_db

    if knee <= 0.01:
        out = input_db if input_db <= thresh else thresh + (input_db - thresh) / ratio
    else:
        half = knee * 0.5
        if input_db <= thresh - half:
            out = input_db
        elif input_db >= thresh + half:
            out = thresh + (input_db - thresh) / ratio
        else:
            delta = input_db - (thresh - half)
            out = input_db + ((1.0 / ratio - 1.0) * delta * delta) / (2.0 * knee)
    return out + makeup


class PresetStoreCorruptError(ValueError):
    """Raised when the shared preset file exists on disk but is corrupt or structurally invalid."""


class AudioTrackPresetStore:
    """Cross-project shared preset store persisted in BatchTextVideo/audio_track_presets.json."""

    def __init__(self, directory=None):
        base_dir = Path(directory) if directory else (APP_ROOT / "BatchTextVideo")
        self.directory = data_directory(base_dir).path
        self.path = self.directory / PRESET_FILENAME
        self.last_load_error = ""

    def _read_user_presets_strict(self):
        with _PRESET_LOCK:
            managed = data_file(self.path)
            if not managed.exists():
                return []
            try:
                payload = managed.read_json()
            except Exception as exc:
                raise PresetStoreCorruptError(
                    f"跨项目音频预设文件 JSON 已损坏（{self.path}），已保留原文件未覆盖：{exc}"
                ) from exc
            if not isinstance(payload, dict):
                raise PresetStoreCorruptError(
                    f"跨项目音频预设文件格式异常（根节点不是对象：{self.path}），已保留原文件未覆盖。"
                )
            if "presets" not in payload:
                items = []
            else:
                items = payload.get("presets")
                if not isinstance(items, list):
                    raise PresetStoreCorruptError(
                        f"跨项目音频预设文件格式异常（presets 字段不是列表：{self.path}），已保留原文件未覆盖。"
                    )
            result = []
            seen = set()
            for item in items:
                if not isinstance(item, dict):
                    raise PresetStoreCorruptError(
                        f"跨项目音频预设文件包含非法条目（{self.path}），已保留原文件未覆盖。"
                    )
                name = str(item.get("name", "")).strip()
                if not name:
                    continue
                pid = str(item.get("id") or f"user:{uuid.uuid4().hex[:10]}")
                if pid in seen:
                    pid = f"user:{uuid.uuid4().hex[:10]}"
                seen.add(pid)
                result.append({
                    "id": pid,
                    "name": name,
                    "builtin": False,
                    "fx": normalize_track_fx(item.get("fx")),
                })
            return result

    def _load_user_presets(self):
        try:
            presets = self._read_user_presets_strict()
            self.last_load_error = ""
            return presets
        except PresetStoreCorruptError as exc:
            self.last_load_error = str(exc)
            return []

    def _save_user_presets(self, presets):
        with _PRESET_LOCK:
            data_directory(self.directory).ensure(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "presets": [
                    {
                        "id": item["id"],
                        "name": item["name"],
                        "fx": normalize_track_fx(item["fx"]),
                    }
                    for item in presets
                ],
            }
            data_file(self.path).write_json(payload, indent=2)

    def list_presets(self):
        """Return user cross-project presets first, followed by built-in Fairlight-style presets."""
        users = self._load_user_presets()
        builtins = [copy.deepcopy(item) for item in BUILTIN_PRESETS]
        return users + builtins

    def save_preset(self, name, fx):
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("预设名称不能为空。")
        normalized_fx = normalize_track_fx(fx)
        with _PRESET_LOCK:
            # Strict read prevents silently overwriting a corrupt preset file on disk.
            users = self._read_user_presets_strict()
            existing = next((item for item in users if item["name"] == clean_name), None)
            if existing is not None:
                existing["fx"] = normalized_fx
                saved = existing
            else:
                saved = {
                    "id": f"user:{uuid.uuid4().hex[:10]}",
                    "name": clean_name,
                    "builtin": False,
                    "fx": normalized_fx,
                }
                users.insert(0, saved)
            self._save_user_presets(users)
            self.last_load_error = ""
            return copy.deepcopy(saved)

    def delete_preset(self, preset_id):
        with _PRESET_LOCK:
            users = self._read_user_presets_strict()
            remaining = [item for item in users if item["id"] != preset_id]
            if len(remaining) == len(users):
                return False
            self._save_user_presets(remaining)
            self.last_load_error = ""
            return True
