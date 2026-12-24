"""Saved controls for regular chat and video windows, with no conversation content."""
from model.AppDataStorage import data_file


class PanelPreferences:
    def __init__(self, store):
        self.file = None if store.is_private else data_file(store.root / 'panel-preferences.json')
        self.values = {}
        if self.file is not None:
            try:
                values = self.file.read_json()
            except (FileNotFoundError, ValueError, UnicodeError):
                return
            if isinstance(values, dict):
                self.values = values

    def save(self, **changes):
        if self.file is None:
            return
        values = {**self.values, **changes}
        if values != self.values:
            self.file.write_json(values)
            self.values = values
