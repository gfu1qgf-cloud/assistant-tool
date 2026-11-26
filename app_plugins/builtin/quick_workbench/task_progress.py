"""Summarize the host queue without inventing an aggregate percentage."""
from dataclasses import dataclass


@dataclass(frozen=True)
class TaskIndicator:
    running: int = 0
    queued: int = 0
    title: str = ""
    stage: str = ""
    percent: int | None = None

    @property
    def active(self):
        return bool(self.running or self.queued)

    @property
    def spinning(self):
        return bool(self.running and self.percent is None)

    @property
    def badge(self):
        if not self.running:
            return "排队" if self.queued else ""
        return "…" if self.percent is None else f"{self.percent}%"

    @property
    def caption(self):
        counts = " / ".join(part for part in (
            f"{self.running} 执行中" if self.running else "",
            f"{self.queued} 排队" if self.queued else "",
        ) if part)
        return f"后台 · {counts}" if counts else ""


def task_indicator(rows):
    working = [row for row in rows if row["status"] in ("running", "canceling")]
    queued = [row for row in rows if row["status"] == "queued"]
    if working:
        # Prefer a running task with real progress, then an indeterminate task.
        row = min(working, key=lambda row: (row["status"] != "running", row["percent"] is None))
        percent = row["percent"] if row["status"] == "running" else None
        return TaskIndicator(len(working), len(queued), row["title"], row["stage"], percent)
    if queued:
        return TaskIndicator(queued=len(queued), title=queued[0]["title"], stage=queued[0]["stage"])
    return TaskIndicator()
