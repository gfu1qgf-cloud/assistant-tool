"""Learn the most used operation and choice; never keep source paths."""
from pathlib import Path


HISTORY_FILE = "route_history.json"
MAX_ROUTES = 256


def file_kind(files, image_extensions):
    extensions = {Path(path).suffix.casefold() for path in files}
    kinds = {"image" if extension in image_extensions else extension for extension in extensions}
    return next(iter(kinds)) if len(kinds) == 1 and "" not in kinds else None


class RouteHistory:
    def __init__(self, rows=()):
        self.counts = {}
        for row in rows[-MAX_ROUTES:] if isinstance(rows, list) else ():
            if not isinstance(row, list) or len(row) != 4:
                continue
            group, operation, choice, count = row
            if (isinstance(group, str) and 0 < len(group) <= 24 and isinstance(operation, str)
                    and 0 < len(operation) <= 80 and type(choice) is int and 0 <= choice <= 1000
                    and type(count) is int and 0 < count <= 1_000_000):
                self.counts[(group, operation, choice)] = count

    def record(self, route):
        count = self.counts.pop(route, 0)
        self.counts[route] = min(count + 1, 1_000_000)
        if len(self.counts) > MAX_ROUTES:
            del self.counts[next(iter(self.counts))]

    def preferred(self, group, eligible):
        # On a tie use the most recently successful route.
        entries = ((operation, choice, count) for (kind, operation, choice), count in reversed(self.counts.items())
                   if group == kind and (operation, choice) in eligible)
        best = max(entries, key=lambda item: item[2], default=None)
        return best[:2] if best else None

    def rows(self):
        return [[*route, count] for route, count in self.counts.items()]
