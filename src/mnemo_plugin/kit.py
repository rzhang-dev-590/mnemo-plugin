"""Small building blocks the bundled personal tools share (and your own extra tools may use):

    from mnemo_plugin.kit import JsonStore, DailyLimit, trigger, background, chat_number

JsonStore    one JSON file, a lock, atomic writes, a ".bak" of the previous version, optional dated copies.
DailyLimit   "at most N of these per UTC day", kept in a JsonStore.
trigger      ask mnemo to run a turn now (POST /v1/trigger) in a given conversation.
background   register a loop that runs next to the server (started and stopped by the server, never at import time).
chat_number  the conversation number a tool context carries, or None when it should fall back to mnemo's default.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import re
import shutil
import threading
from pathlib import Path
from typing import Any, Callable, Iterator

from .config import Config
from .registry import ToolError
from .scheduler import PermanentError, TransientError, http_trigger

log = logging.getLogger("mnemo_plugin.kit")

__all__ = ["JsonStore", "DailyLimit", "trigger", "background", "chat_number", "PermanentError", "TransientError",
           "env", "env_int", "env_bool", "start_background", "stop_background", "utcnow"]


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def env_bool(name: str, default: bool = False) -> bool:
    v = env(name)
    return default if not v else v.lower() in ("1", "true", "yes", "on")


def chat_number(chat: Any) -> int | None:
    """A conversation number mnemo understands: any non-zero integer (positive for numeric keys such as a Telegram chat,
    negative for text keys such as the web page). None means "mnemo's default conversation"."""
    return chat if isinstance(chat, int) and not isinstance(chat, bool) and chat != 0 else None


# ------------------------------------------------------------------------------------------------------ JsonStore

class JsonStore:
    """A JSON object kept in one file. Every change goes through update() (or load()+save() under `lock`)."""

    def __init__(self, path: str | os.PathLike, default: Callable[[], dict] = dict, backup_dir: str | os.PathLike | None = None,
                 keep: int = 10, label: str = "local"):
        self.path = Path(path)
        self.default = default
        self.backup_dir = Path(backup_dir) if backup_dir else None
        self.keep, self.label = keep, label
        self.lock = threading.RLock()

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self.default()
        except (OSError, ValueError):
            raise ToolError(f"{self.path.name} 读取失败（文件损坏？同目录的 {self.path.name}.bak 是上一个版本）") from None
        if not isinstance(data, dict):
            raise ToolError(f"{self.path.name} 的内容不是 JSON 对象")
        return data

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        if self.path.exists():
            with contextlib.suppress(OSError):
                os.replace(self.path, self.path.with_name(self.path.name + ".bak"))
        os.replace(tmp, self.path)

    @contextlib.contextmanager
    def update(self) -> Iterator[dict]:
        """with store.update() as d: ...mutate d...   Saved when the block ends normally; an exception saves nothing."""
        with self.lock:
            d = self.load()
            yield d
            self.save(d)

    def backup(self) -> Path | None:
        """A dated copy before a change (None when there is nothing to copy yet). Keeps the newest `keep`.
        Raises ToolError when the copy cannot be made, so the caller can refuse to change anything."""
        if self.backup_dir is None or not self.path.exists():
            return None
        try:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            now = utcnow()
            dest = self.backup_dir / f"{self.label}.{now:%Y%m%d-%H%M%S}-{now.microsecond:06d}.json"
            shutil.copy2(self.path, dest)
            prune(self.backup_dir, self.label, self.keep, "json")
        except OSError as e:
            raise ToolError(f"备份失败（{e.strerror}），为避免丢数据，这次没有修改") from None
        return dest


def prune(directory: Path, label: str, keep: int, ext: str) -> None:
    rx = re.compile(rf"^{re.escape(label)}\.\d{{8}}-\d{{6}}-\d{{3,6}}\.{re.escape(ext)}$")
    for p in sorted(n for n in directory.iterdir() if rx.match(n.name))[:-keep] if keep > 0 else []:
        with contextlib.suppress(OSError):
            p.unlink()


class DailyLimit:
    """Counts per name and UTC day; only today is kept."""

    def __init__(self, store: JsonStore):
        self.store = store

    @staticmethod
    def today() -> str:
        return utcnow().date().isoformat()

    def used(self, name: str) -> int:
        try:
            return int(self.store.load().get(name, {}).get(self.today(), 0))
        except ToolError:
            return 0

    def take(self, name: str, limit: int, what: str = "今天的次数") -> int:
        """Counts one use. Raises ToolError when `limit` is reached (limit <= 0 means never allowed)."""
        with self.store.update() as d:
            today = self.today()
            n = int(d.get(name, {}).get(today, 0))
            if limit <= 0 or n >= limit:
                raise ToolError(f"{what}已用完（上限 {limit}，UTC 0 点重置）")
            d[name] = {today: n + 1}
            return n + 1

    def give_back(self, name: str) -> None:
        with self.store.update() as d:
            today = self.today()
            n = int(d.get(name, {}).get(today, 0))
            if n > 0:
                d[name] = {today: n - 1}


# ------------------------------------------------------------------------------------------------------ trigger

def trigger(cfg: Config, prompt: str, label: str, chat: Any = None) -> None:
    """Asks mnemo to run `prompt` as a scheduled turn now. Raises TransientError (try again later) or PermanentError."""
    if not (cfg.mnemo_url and cfg.mnemo_api_key):
        raise PermanentError("MNEMO_URL / MNEMO_API_KEY 未设置，无法让 mnemo 发消息")
    task: dict = {"prompt": prompt, "label": label}
    n = chat_number(chat)
    if n is not None:
        task["chat"] = n
    http_trigger(cfg)(task)


# ------------------------------------------------------------------------------------------------------ background

class _Job:
    def __init__(self, name: str, fn: Callable[[Config, threading.Event], None], enabled: Callable[[Config], bool]):
        self.name, self.fn, self.enabled = name, fn, enabled
        self.thread: threading.Thread | None = None


_JOBS: dict[str, _Job] = {}
_STOP = threading.Event()


def background(name: str, enabled: Callable[[Config], bool] = lambda cfg: True):
    """Registers fn(cfg, stop) to run on its own thread while the server runs. fn should loop on `stop.wait(seconds)`.
    It only starts when enabled(cfg) is true, and never at import time."""
    def deco(fn):
        _JOBS[name] = _Job(name, fn, enabled)
        return fn

    return deco


def start_background(cfg: Config) -> list[str]:
    _STOP.clear()
    started = []
    for job in _JOBS.values():
        if job.thread and job.thread.is_alive() or not job.enabled(cfg):
            continue
        job.thread = threading.Thread(target=_guard, args=(job, cfg), name=f"bg-{job.name}", daemon=True)
        job.thread.start()
        started.append(job.name)
    return started


def _guard(job: _Job, cfg: Config) -> None:
    try:
        job.fn(cfg, _STOP)
    except Exception:
        log.exception("background job %s stopped", job.name)


def stop_background(timeout: float = 5.0) -> None:
    _STOP.set()
    for job in _JOBS.values():
        if job.thread and job.thread.is_alive():
            job.thread.join(timeout)
