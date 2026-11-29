"""进程内日档凭证树缓存:每个进程只保留最近一次提交成功的树。

缓存语义(与发布/出证流程配合)
--------------------------------
* 键为 (磅房, UTC 日);每个进程每个键至多一条记录,且只保存**最近一次
  提交成功**的版本。同一键再次提交成功即整体替换,因此缓存天然只含
  每个键的最新版;不同键之间后提交者整体替换先提交者,始终至多一条。
* 缓存项不可变:建树在副本上进行,旧树在新版构建期间仍可安全出证。
* 缓存只在数据库事务**提交成功之后**更新(由 db.publish 的提交回调
  驱动),入库失败的批次不会改变缓存;回调在数据库写锁内按实际提交
  顺序串行执行。
* 缓存不参与持久化,进程重启即空;未命中时按原法由分钟桶完整重建。
"""

from __future__ import annotations

import threading
from typing import Optional, Sequence


class CachedTree:
    """某 (磅房, UTC 日) 某一已提交版本的不可变凭证树快照。

    Attributes
    ----------
    version:
        该树对应的版号。
    buckets:
        1440 个 (车次, 净重) 分钟桶。
    prefix:
        1441 个前缀累计边界值 P[0..1440]。
    levels:
        完整 Merkle 各层(叶子层 -> 根层)。
    """

    __slots__ = ("version", "buckets", "prefix", "levels")

    def __init__(
        self,
        version: int,
        buckets: Sequence[tuple[int, int]],
        prefix: Sequence[tuple[int, int]],
        levels: Sequence[Sequence[bytes]],
    ) -> None:
        self.version = version
        self.buckets = tuple(buckets)
        self.prefix = tuple(prefix)
        self.levels = tuple(tuple(layer) for layer in levels)


class TreeCache:
    """每进程单条的已提交凭证树缓存。线程安全。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._key: Optional[tuple[str, str]] = None
        self._entry: Optional[CachedTree] = None

    def get(self, weighhouse: str, day: str) -> Optional[CachedTree]:
        """取缓存项;键不匹配(含被其他磅房/日替换)或为空时返回 None。"""
        with self._lock:
            if self._key == (weighhouse, day) and self._entry is not None:
                return self._entry
            return None

    def put(self, weighhouse: str, day: str, entry: CachedTree) -> None:
        """登记一次**提交成功**的树。按实际调用(提交)顺序整体替换,
        因此缓存至多保留一条记录。"""
        with self._lock:
            self._key = (weighhouse, day)
            self._entry = entry

    def clear(self) -> None:
        """清空缓存(主要供测试使用)。"""
        with self._lock:
            self._key = None
            self._entry = None

    def stats(self) -> dict:
        """观测用:返回当前缓存键与版号;不暴露树材料。"""
        with self._lock:
            return {
                "cached": self._key is not None,
                "weighhouse": None if self._key is None else self._key[0],
                "day": None if self._key is None else self._key[1],
                "version": None if self._entry is None else self._entry.version,
            }
