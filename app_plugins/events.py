"""Decoupled publish/subscribe event bus for plugins and host services."""

from dataclasses import dataclass
import fnmatch
import logging
import threading
import time
from typing import Any, Callable
from uuid import uuid4


@dataclass(frozen=True)
class PluginEvent:
    """Immutable event envelope delivered across plugins without direct coupling."""

    topic: str
    source: str
    payload: Any = None
    timestamp: float = 0.0


class PluginEventBus:
    """In-process topic event bus with wildcard patterns and error isolation."""

    def __init__(self, logger=None):
        self._lock = threading.RLock()
        self._subscriptions = {}
        self._logger = logger

    def subscribe(self, owner: str, pattern: str, handler: Callable[[PluginEvent], Any]) -> str:
        owner_id = str(owner or "").strip()
        topic_pattern = str(pattern or "").strip()
        if not owner_id:
            raise ValueError("订阅事件必须提供 owner（插件 ID 或 core）。")
        if not topic_pattern:
            raise ValueError("订阅事件必须提供非空 topic 模式。")
        if not callable(handler):
            raise TypeError("事件处理器必须可调用。")
        subscription_id = uuid4().hex
        with self._lock:
            self._subscriptions[subscription_id] = (owner_id, topic_pattern, handler)
        return subscription_id

    def unsubscribe(self, subscription_id: str) -> bool:
        with self._lock:
            return self._subscriptions.pop(str(subscription_id), None) is not None

    def unsubscribe_owner(self, owner: str) -> int:
        owner_id = str(owner or "").strip()
        with self._lock:
            to_remove = [
                sub_id
                for sub_id, (sub_owner, _, _) in self._subscriptions.items()
                if sub_owner == owner_id
            ]
            for sub_id in to_remove:
                self._subscriptions.pop(sub_id, None)
            return len(to_remove)

    def subscriber_count(self, owner: str = None) -> int:
        with self._lock:
            if owner is None:
                return len(self._subscriptions)
            owner_id = str(owner or "").strip()
            return sum(1 for sub_owner, _, _ in self._subscriptions.values() if sub_owner == owner_id)

    def publish(self, source: str, topic: str, payload: Any = None):
        source_id = str(source or "").strip() or "core"
        topic_name = str(topic or "").strip()
        if not topic_name:
            raise ValueError("发布事件必须提供非空 topic。")
        event = PluginEvent(
            topic=topic_name,
            source=source_id,
            payload=payload,
            timestamp=time.time(),
        )
        with self._lock:
            matched = [
                (sub_id, sub_owner, handler)
                for sub_id, (sub_owner, pattern, handler) in self._subscriptions.items()
                if fnmatch.fnmatchcase(topic_name, pattern)
            ]
        errors = []
        delivered = 0
        for _, sub_owner, handler in matched:
            try:
                handler(event)
                delivered += 1
            except Exception as error:
                errors.append((sub_owner, error))
                if self._logger:
                    try:
                        self._logger(f"[事件总线] {sub_owner} 处理 {topic_name} 失败：{error}")
                    except Exception:
                        pass
                else:
                    logging.getLogger("assistant_tool").exception(
                        "插件事件订阅者 %s 处理 %s 失败", sub_owner, topic_name
                    )
        return {"delivered": delivered, "errors": errors, "event": event}
