"""Local, bounded usage ranking for registered menu commands."""
import json
import math
import time
from model.AppDataStorage import require_managed_file


PRIMARY_LIMIT = 8
HIGHLIGHT_LIMIT = 4
BUILTIN_SHORTCUTS = ("quick_workbench.toggle_ball", "quick_workbench.qr_panel")
_HALF_LIFE = 21
_KEEP = 512
_LIMIT_BYTES = 256 * 1024


class PluginMenuUsage:
    def __init__(self, file, clock=None):
        self.file = require_managed_file(file)
        self.clock = clock or time.time
        self.entries = {}
        self.loaded = False
        self.dirty = False

    def day(self):
        return int(self.clock() // 86400)

    @staticmethod
    def _valid_id(value):
        return isinstance(value, str) and "." in value and len(value) <= 160

    def load(self):
        if self.loaded:
            return
        self.loaded = True
        try:
            with self.file.open("rb") as stream:
                raw = stream.read(_LIMIT_BYTES + 1)
            if len(raw) > _LIMIT_BYTES:
                return
            data = json.loads(raw)
        except (OSError, ValueError, RuntimeError):
            return
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("commands"), dict):
            return
        now = self.day()
        for key, entry in list(data["commands"].items())[:_KEEP]:
            if not self._valid_id(key) or not isinstance(entry, dict):
                continue
            score, day = entry.get("score"), entry.get("day")
            if type(score) not in (float, int) or not 0 < score <= 1000:
                continue
            if type(day) is not int or not 0 <= day <= now + 1:
                continue
            self.entries[key] = (float(score), day)

    def score(self, key, today=None):
        score, day = self.entries.get(key, (0, 0))
        today = self.day() if today is None else today
        return score * math.exp2(-max(0, today - day) / _HALF_LIFE)

    def record(self, key):
        if not self._valid_id(key):
            return False
        self.load()
        today = self.day()
        self.entries[key] = (min(self.score(key, today) + 1, 1000), today)
        if len(self.entries) > _KEEP:
            drop = min(self.entries, key=lambda item: (self.score(item, today), self.entries[item][1], item))
            self.entries.pop(drop)
        self.dirty = True
        return True

    def flush(self):
        if not self.dirty:
            return
        today = self.day()
        payload = {key: {"score": round(score, 6), "day": day}
                   for key, (score, day) in self.entries.items() if self.score(key, today) >= 0.05}
        self.file.write_json({"version": 1, "commands": payload})
        self.dirty = False


def arrange_menu(groups, usage):
    """Rank complete entries, keeping existing command submenus together."""
    usage.load()
    today = usage.day()
    shortcuts = {key: index for index, key in enumerate(BUILTIN_SHORTCUTS)}
    default_priority = len(shortcuts)
    rows = []
    for ordinal, (group, keys) in enumerate(groups.items()):
        hotness = sum(usage.score(key, today) for key in keys)
        shortcut = min((shortcuts.get(key, default_priority) for key in keys), default=default_priority)
        rows.append((group, hotness, shortcut, ordinal))
    # One trial is enough to bring a buried command into reach, but not enough
    # to label it as a frequent command. Existing order breaks near-ties.
    ranked = sorted(rows, key=lambda row: (-round(row[1], 4), row[2], row[3]))
    primary = [row[0] for row in ranked[:PRIMARY_LIMIT]]
    secondary = [row[0] for row in ranked[PRIMARY_LIMIT:]]
    hot = {row[0]: index + 1 for index, row in enumerate(ranked[:HIGHLIGHT_LIMIT]) if row[1] >= 2.5}
    return primary, secondary, hot
