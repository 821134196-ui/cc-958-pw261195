"""行存储：带 xid 标记的多版本风格行仓。

每个主键值对应一个 StagedRow 链表（按创建顺序），提交时把最上面的
快照“发布”成所有连接可见的已提交版本：
- committed 行：committed=True，无事务可见性限制；
- 事务内新建/改动的行：committed=False，xid 标记所属事务，仅该事务可见；
- 删除：在 staged 链顶压一个带 deleted 标记的快照（墓碑），提交后墓碑
  转成已提交墓碑，旧物理行仍保留但不可见。

纯内存实现，引擎用一把大锁保护所有结构，阻塞等待通过条件变量完成。
"""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class StagedRow:
    """某个主键值在某时刻的一版行数据。"""

    data: dict[str, Any]
    xid: Optional[int] = None          # None 表示已提交版本
    deleted: bool = False              # 墓碑快照
    committed: bool = False
    prev: Optional["StagedRow"] = field(default=None, repr=False)


class RowStore:
    def __init__(self):
        # table -> pk_value(元组) -> StagedRow 链（顶为最新）
        self._rows: dict[str, dict[tuple, StagedRow]] = {}

    def reset(self):
        self._rows.clear()

    def _bucket(self, table: str) -> dict[tuple, StagedRow]:
        return self._rows.setdefault(table, {})

    # ------------------------------------------------------------------ 写
    def insert(self, table: str, pk: tuple, data: dict, xid: int) -> StagedRow:
        """事务内插入一行，返回暂存快照。"""
        bucket = self._bucket(table)
        top = bucket.get(pk)
        if top is not None and self._visible(top, xid) and not top.deleted:
            raise KeyError(f"主键 {pk} 已存在")
        snap = StagedRow(data=dict(data), xid=xid, committed=False, prev=top)
        bucket[pk] = snap
        return snap

    def stage_update(self, table: str, pk: tuple, new_data: dict, xid: int) -> StagedRow:
        """在当前可见版本之上压一版修改快照。"""
        top = self._bucket(table)[pk]
        snap = StagedRow(data=dict(new_data), xid=xid, committed=False, prev=top)
        self._bucket(table)[pk] = snap
        return snap

    def stage_delete(self, table: str, pk: tuple, xid: int) -> StagedRow:
        """压一个墓碑快照。"""
        top = self._bucket(table)[pk]
        snap = StagedRow(
            data=dict(top.data), xid=xid, deleted=True, committed=False, prev=top
        )
        self._bucket(table)[pk] = snap
        return snap

    def restore(self, snap: StagedRow):
        """回滚：把链顶恢复成 snap.prev（撤销一次暂存压栈）。"""
        # 通过对象身份找到所在桶；引擎回滚按表批量调用，所以这里做一次扫描定位
        for table, bucket in self._rows.items():
            for pk, top in bucket.items():
                if top is snap:
                    if snap.prev is None:
                        del bucket[pk]
                    else:
                        bucket[pk] = snap.prev
                    return
        raise RuntimeError("回滚失败：找不到暂存快照")

    # ------------------------------------------------------------------ 读
    @staticmethod
    def _visible(snap: StagedRow, xid: Optional[int]) -> bool:
        return snap.committed or snap.xid == xid

    def get(self, table: str, pk: tuple, xid: Optional[int]) -> Optional[StagedRow]:
        """取某事务视角下该主键的最新可见快照（墓碑/不可见则继续向下找）。"""
        snap = self._bucket(table).get(pk)
        while snap is not None:
            if self._visible(snap, xid):
                return snap
            snap = snap.prev
        return None

    def visible_rows(self, table: str, xid: Optional[int]):
        """枚举某事务视角下全部可见且未删除的行。"""
        for pk, top in self._bucket(table).items():
            snap = self.get(table, pk, xid)
            if snap is not None and not snap.deleted:
                yield pk, snap

    # ------------------------------------------------------------------ 提交
    def publish(self, xid: int):
        """事务提交：把它压的所有快照转为已提交版本。"""
        for bucket in self._rows.values():
            for snap in bucket.values():
                cur = snap
                while cur is not None:
                    if cur.xid == xid and not cur.committed:
                        cur.committed = True
                        cur.xid = None
                    cur = cur.prev

    def dump(self, table: str, xid: Optional[int] = None):
        """调试用：导出可见行（pk -> data）。"""
        return {pk: dict(snap.data) for pk, snap in self.visible_rows(table, xid)}
