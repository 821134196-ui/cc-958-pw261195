"""行级锁管理器。

锁模型（演示用的简化 2PL）：
- X 锁：INSERT/UPDATE/DELETE 触及的行，事务持有到提交/回滚；
- 同一事务可重入；
- 等待在条件变量上阻塞，带超时；进入第一次等待前触发 on_wait 回调，
  演示脚本用它做跨线程步调同步，确保“B 真的卡在锁上”再往下走。
"""

import threading
from .errors import LockTimeoutError


class LockManager:
    def __init__(self, shared_lock, on_wait=None):
        # 条件变量必须建在引擎大锁上：wait() 会释放它，等待期间别的连接
        # 才能进入引擎临界区继续推进事务，否则会自锁（持锁等锁）。
        self._cond = threading.Condition(shared_lock)
        # (table, pk) -> 持有 xid
        self._xlocks: dict[tuple, int] = {}
        self.on_wait = on_wait

    def reset(self):
        with self._cond:
            self._xlocks.clear()

    def acquire_x(self, table: str, pk: tuple, xid: int, timeout: float = 10.0):
        key = (table, tuple(pk))
        with self._cond:
            wait_announced = False
            while True:
                holder = self._xlocks.get(key)
                if holder is None or holder == xid:
                    break
                if not wait_announced:
                    wait_announced = True
                    if self.on_wait is not None:
                        # 回调只做事件通知，不阻塞、不回头抢引擎锁
                        self.on_wait("lock-wait", key, xid)
                if not self._cond.wait(timeout=timeout):
                    raise LockTimeoutError(
                        f"等待 {key} 的行锁超时（持有者事务 {holder}）"
                    )
            self._xlocks[key] = xid

    def release_all(self, xid: int):
        with self._cond:
            for key in [k for k, owner in self._xlocks.items() if owner == xid]:
                del self._xlocks[key]
            self._cond.notify_all()

    def holder_of(self, table: str, pk: tuple) -> int | None:
        with self._cond:
            return self._xlocks.get((table, tuple(pk)))

    def dump(self) -> list[str]:
        with self._cond:
            return [
                f"X锁 {table} pk={list(pk)} -> 事务{xid}"
                for (table, pk), xid in sorted(
                    self._xlocks.items(), key=lambda kv: str(kv[0])
                )
            ]
