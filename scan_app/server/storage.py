"""线程安全的内存会话 / 结果缓存。

契约（API.md v0.2 §5.1 / §5.4）：
- 会话：上限 40 个，TTL 2 小时，保存解码后的原图（BGR numpy）、宽高、名称；
  另可缓存预览/缩略图 JPEG，避免重复计算。
- 结果图：上限 80 张，TTL 2 小时，保存编码后的二进制。

额外以“解码后总像素字节数”为第二道闸门（默认 1.2 GiB），防止一次上传多张
超大图把 15 GB 内存的机器拖垮。全部操作在同一个可重入锁保护下进行，
供 Flask ``threaded=True`` 多线程访问。
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field

import numpy as np

# ---------------------------------------------------------------------------
# 可调限制
# ---------------------------------------------------------------------------

SESSION_TTL = 2 * 3600.0          # 会话有效期（秒）
MAX_SESSIONS = 40                 # 会话数上限
MAX_SESSION_BYTES = 1200 * 1024 * 1024  # 解码后像素总预算（字节），约 1.2 GiB

RESULT_TTL = 2 * 3600.0           # 结果图有效期（秒）
MAX_RESULTS = 80                  # 结果图数量上限
MAX_RESULT_BYTES = 600 * 1024 * 1024    # 结果图总预算（字节）

#: 每个会话缓存多少个预览尺寸
PREVIEW_CACHE_DEPTH = 3
THUMB_LONG_SIDE = 320


def _now() -> float:
    return time.time()


def _token(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


# ---------------------------------------------------------------------------
# 数据对象
# ---------------------------------------------------------------------------


@dataclass
class Session:
    """一次上传/选图建立的会话。``bgr`` 为已按 EXIF 方向校正的原图。"""

    id: str
    name: str
    bgr: np.ndarray
    width: int
    height: int
    created: float
    last_access: float
    thumb: bytes | None = None
    #: max_long_side -> JPEG bytes
    previews: dict[int, bytes] = field(default_factory=dict)

    @property
    def nbytes(self) -> int:
        base = int(self.bgr.nbytes)
        base += sum(len(v) for v in self.previews.values())
        if self.thumb:
            base += len(self.thumb)
        return base

    def touch(self) -> None:
        self.last_access = _now()


@dataclass
class Result:
    id: str
    data: bytes
    ext: str          # "jpg" | "png"
    mime: str
    created: float


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------


class Store:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, Session] = {}
        self._results: dict[str, Result] = {}

    # -- 会话 -------------------------------------------------------------

    def create_session(self, name: str, bgr: np.ndarray) -> Session:
        """登记会话（自动淘汰过期 / 最旧 / 超预算的会话）。"""
        h, w = bgr.shape[:2]
        with self._lock:
            self._prune_sessions_locked()
            # 数量上限
            while len(self._sessions) >= MAX_SESSIONS:
                self._evict_oldest_session_locked()
            # 字节预算：先保证能装下新图（否则清空到剩不下也要腾）
            pending = int(bgr.nbytes)
            while (
                self._sessions
                and self._session_bytes_locked() + pending > MAX_SESSION_BYTES
            ):
                self._evict_oldest_session_locked()

            sid = self._unique_sid_locked()
            ts = _now()
            session = Session(
                id=sid,
                name=name,
                bgr=bgr,
                width=w,
                height=h,
                created=ts,
                last_access=ts,
            )
            self._sessions[sid] = session
            return session

    def get_session(self, sid: str) -> Session | None:
        with self._lock:
            self._prune_sessions_locked()
            session = self._sessions.get(sid)
            if session is None:
                return None
            session.touch()
            return session

    def delete_session(self, sid: str) -> bool:
        with self._lock:
            return self._sessions.pop(sid, None) is not None

    def session_count(self) -> int:
        with self._lock:
            self._prune_sessions_locked()
            return len(self._sessions)

    def _unique_sid_locked(self) -> str:
        while True:
            sid = _token("s_")
            if sid not in self._sessions:
                return sid

    def _session_bytes_locked(self) -> int:
        return sum(s.nbytes for s in self._sessions.values())

    def _evict_oldest_session_locked(self) -> None:
        if not self._sessions:
            return
        oldest = min(self._sessions.values(), key=lambda s: s.last_access)
        self._sessions.pop(oldest.id, None)

    def _prune_sessions_locked(self) -> None:
        cutoff = _now() - SESSION_TTL
        expired = [sid for sid, s in self._sessions.items() if s.last_access < cutoff]
        for sid in expired:
            self._sessions.pop(sid, None)

    # -- 预览 / 缩略图缓存 -------------------------------------------------

    def get_cached_preview(self, sid: str, max_side: int) -> bytes | None:
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                return None
            return session.previews.get(max_side)

    def set_cached_preview(self, sid: str, max_side: int, data: bytes) -> None:
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                return
            if max_side not in session.previews and len(session.previews) >= PREVIEW_CACHE_DEPTH:
                session.previews.pop(next(iter(session.previews)), None)
            session.previews[max_side] = data

    def get_thumb(self, sid: str) -> bytes | None:
        with self._lock:
            session = self._sessions.get(sid)
            return session.thumb if session else None

    def set_thumb(self, sid: str, data: bytes) -> None:
        with self._lock:
            session = self._sessions.get(sid)
            if session is not None:
                session.thumb = data

    # -- 结果图 -----------------------------------------------------------

    def add_result(self, data: bytes, ext: str, rid: str | None = None) -> Result:
        ext = ext.lower().lstrip(".")
        mime = "image/png" if ext == "png" else "image/jpeg"
        with self._lock:
            self._prune_results_locked()
            while len(self._results) >= MAX_RESULTS:
                self._evict_oldest_result_locked()
            pending = len(data)
            while (
                self._results
                and self._result_bytes_locked() + pending > MAX_RESULT_BYTES
            ):
                self._evict_oldest_result_locked()
            if rid is None:
                rid = self._unique_rid_locked()
            elif rid in self._results:
                self._results.pop(rid, None)
            result = Result(id=rid, data=data, ext=ext, mime=mime, created=_now())
            self._results[rid] = result
            return result

    def get_result(self, rid: str) -> Result | None:
        with self._lock:
            self._prune_results_locked()
            return self._results.get(rid)

    def result_count(self) -> int:
        with self._lock:
            self._prune_results_locked()
            return len(self._results)

    def _unique_rid_locked(self) -> str:
        while True:
            rid = _token("r_")
            if rid not in self._results:
                return rid

    def _result_bytes_locked(self) -> int:
        return sum(len(r.data) for r in self._results.values())

    def _evict_oldest_result_locked(self) -> None:
        if not self._results:
            return
        oldest = min(self._results.values(), key=lambda r: r.created)
        self._results.pop(oldest.id, None)

    def _prune_results_locked(self) -> None:
        cutoff = _now() - RESULT_TTL
        expired = [rid for rid, r in self._results.items() if r.created < cutoff]
        for rid in expired:
            self._results.pop(rid, None)

    # -- 调试 -------------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            self._prune_sessions_locked()
            self._prune_results_locked()
            return {
                "sessions": len(self._sessions),
                "sessions_bytes": self._session_bytes_locked(),
                "results": len(self._results),
                "results_bytes": self._result_bytes_locked(),
            }


#: 进程级单例（app.py 直接使用）
STORE = Store()
