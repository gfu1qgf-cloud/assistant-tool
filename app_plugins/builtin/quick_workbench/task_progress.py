"""Summarize the host queue without inventing an aggregate percentage."""
from dataclasses import dataclass


@dataclass(frozen=True)
class TaskIndicator:
    running: int = 0
    queued: int = 0
    title: str = ""
    stage: str = ""
    percent: int | None = None
    paused: int = 0

    @property
    def active(self):
        return bool(self.running or self.queued or self.paused)

    @property
    def spinning(self):
        return bool(self.running and self.percent is None)

    @property
    def badge(self):
        if not self.running:
            if self.queued:
                return "排队"
            return "暂停" if self.paused else ""
        return "…" if self.percent is None else f"{self.percent}%"

    @property
    def caption(self):
        counts = " / ".join(part for part in (
            f"{self.running} 执行中" if self.running else "",
            f"{self.queued} 排队" if self.queued else "",
            f"{self.paused} 暂停" if self.paused else "",
        ) if part)
        return f"后台 · {counts}" if counts else ""


def task_indicator(rows):
    working = [row for row in rows if row["status"] in ("running", "canceling")]
    queued = [row for row in rows if row["status"] == "queued"]
    paused = [row for row in rows if row["status"] == "paused"]
    if working:
        # Prefer a running task with real progress, then an indeterminate task.
        row = min(working, key=lambda row: (row["status"] != "running", row["percent"] is None))
        percent = row["percent"] if row["status"] == "running" else None
        return TaskIndicator(len(working), len(queued), row["title"], row["stage"], percent, paused=len(paused))
    if queued:
        return TaskIndicator(queued=len(queued), title=queued[0]["title"], stage=queued[0]["stage"], paused=len(paused))
    if paused:
        return TaskIndicator(title=paused[0]["title"], stage=paused[0]["stage"], paused=len(paused))
    return TaskIndicator()
