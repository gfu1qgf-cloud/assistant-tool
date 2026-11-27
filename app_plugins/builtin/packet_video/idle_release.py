"""Session-scoped release policy for one explicitly selected, exclusive pod."""
from dataclasses import dataclass, field
import time

from .client import tunnel
from .gpu import RELEASED, management_job


@dataclass
class IdleRelease:
    identifier: str
    profile: dict
    seconds: int
    idle_since: float | None = field(default=None, init=False)

    def remaining(self, *, blocked, now):
        if blocked:
            self.idle_since = None
            return None
        if self.idle_since is None:
            self.idle_since = now
        return max(0, self.seconds - int(now - self.idle_since))


def _same_endpoint(ssh, profile):
    return (ssh["host"].casefold().rstrip("."), ssh["user"], ssh["port"]) == (
        profile["host"].casefold().rstrip("."), profile["user"], profile["ssh_port"])


def _queue_empty(client):
    data = client.read_json("/queue")
    if not all(isinstance(data.get(group), list) for group in ("queue_running", "queue_pending")):
        raise RuntimeError("无法确认远端队列状态，未释放 GPU。")
    return not (data["queue_running"] or data["queue_pending"])


def release_if_idle(key, payload, ctx, receipt):
    if receipt.exists():
        return {"held": "仍有未收取的成片，未释放 GPU。"}
    current = management_job("inspect", key, payload, ctx)["instance"]
    if current and current["status"] in RELEASED:
        return {"released": payload["id"]}
    if not current or current["status"] not in {"active", "running"}:
        raise RuntimeError("实例状态不是运行中，未自动终止。请在控制台确认费用和数据。")
    profile = payload["profile"]
    ssh = management_job("ssh", key, payload, ctx)["ssh"]
    if not _same_endpoint(ssh, profile):
        raise RuntimeError("实例的 SSH 地址与授权时不同，未释放 GPU。")
    with tunnel(profile, ctx) as (client, _info):
        for poll in range(2):
            if not _queue_empty(client):
                return {"held": "远端有排队或生成任务，未释放 GPU。"}
            if poll == 0:
                for _step in range(8):
                    ctx.check_canceled()
                    time.sleep(0.15)
        if receipt.exists():
            return {"held": "发现新的待收取记录，未释放 GPU。"}
        ctx.check_canceled()
        accepted = management_job("terminate", key, payload, ctx)
    # Never send DELETE a second time. Only check the provider's state.
    for attempt in range(3):
        if attempt:
            for _step in range(10):
                ctx.check_canceled()
                time.sleep(0.20)
        try:
            current = management_job("inspect", key, payload, ctx)["instance"]
        except RuntimeError:
            break
        if current and current["status"] in RELEASED:
            return {"released": payload["id"]}
    return accepted
