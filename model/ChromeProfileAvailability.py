"""Persistent Chrome iterator exclusions and read-only migration of manual holds."""
from contextlib import closing
import json


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _profile_name(value):
    return (isinstance(value, str) and value.strip() == value
            and 0 < len(value) <= 255 and value not in {".", ".."}
            and not any(char in value for char in "/\\:\x00"))


def legacy_disabled_profiles(preferences):
    blocks = _mapping(preferences.get("account_blocks"))
    links = _mapping(preferences.get("account_block_links"))
    disabled = set()
    # The old store used a direct profile key for disconnected accounts,
    # or a profile-to-account link for a browser with a verified account.
    for key in blocks.keys() | links.keys():
        if not isinstance(key, str) or not key.startswith("profile:"):
            continue
        profile = key.removeprefix("profile:")
        linked = links.get(key)
        hold = _mapping(blocks.get(linked if isinstance(linked, str) else key))
        if _profile_name(profile) and hold.get("kind") == "manual":
            disabled.add(profile)
    return disabled


class ChromeProfileAvailability:
    def __init__(self, namespace):
        self.file = namespace.file("profile_availability.json")
        self.legacy = namespace.storage.for_plugin("flow_assistant").file("queue.sqlite3")

    def _read(self):
        try:
            value = self.file.read_json()
        except FileNotFoundError:
            return {"version": 1, "profiles": {}}
        if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("profiles"), dict):
            raise ValueError("浏览器启停记录格式不受支持，原记录已保留。")
        return value

    def _load(self):
        current = self._read()
        if current.get("legacy_imported") is True or not self.legacy.exists():
            return current
        with closing(self.legacy.connect(read_only=True, timeout=0.25)) as database:
            row = database.execute("SELECT value FROM settings WHERE key = ?", ("preferences",)).fetchone()
        preferences = json.loads(row[0]) if row else {}
        if not isinstance(preferences, dict):
            raise ValueError("旧浏览器启停记录格式异常，未迁移。")
        profiles = {name: False for name in legacy_disabled_profiles(preferences)}
        # Explicit new choices, including re-enabling a migrated browser, win.
        profiles.update(current["profiles"])
        migrated = {**current, "profiles": profiles, "legacy_imported": True}
        self.file.write_json(migrated, indent=2)
        return migrated

    def disabled(self):
        return {name for name, enabled in self._load()["profiles"].items()
                if _profile_name(name) and enabled is False}

    def set_enabled(self, profiles, enabled):
        current = self._load()
        changes = {name: bool(enabled) for name in profiles if _profile_name(name)}
        if changes:
            self.file.write_json({**current, "profiles": {**current["profiles"], **changes}}, indent=2)
