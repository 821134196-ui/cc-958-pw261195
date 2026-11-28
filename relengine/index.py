"""索引层：事务私有 + 已提交两层可见性，索引项的安装/撤回/发布。

索引项 Entry 的生命周期：
1. 语句执行中，INSERT/UPDATE 立即把新项“安装”进索引（带 xid 标记，
   仅本事务可见），同时写一条 undo 记录；
2. 语句结束检查失败 -> 按 undo 记录逐条撤回（MARK_DEL 复活、ADD 摘除），
   语句像没发生过；
3. 事务提交 -> 本事务的项转为已提交（xid 清空），对所有连接可见；
4. 事务回滚 -> 同语句撤回，但作用范围是整个事务的全部 undo。

这样“失败时哪些索引项被撤回”是一份可逐条打印的真实账本，而不是概念。
"""

from dataclasses import dataclass, field
from typing import Any, Optional


# undo 动作类型
UNDO_ADD = "ADD"          # 撤回时摘除该项
UNDO_MARK = "MARK_DEL"    # 撤回时复活该项（清删除标记）


@dataclass
class Entry:
    key: tuple[Any, ...]          # 索引键（NULL 也照常入索引）
    pk: tuple[Any, ...]           # 回指行主键
    xid: Optional[int] = None     # None=已提交，否则为所属事务
    deleted: bool = False         # 事务内删除标记
    # 调试信息，便于在撤回账本里讲清楚每一项的来历
    origin: str = ""              # 例如 "INSERT" / "UPDATE SET" / "DELETE"

    @property
    def committed(self) -> bool:
        return self.xid is None and not self.deleted


class Index:
    def __init__(self, table: str, columns: tuple[str, ...], unique: bool, name: str):
        self.table = table
        self.columns = columns
        self.unique = unique
        self.name = name
        # (key, pk) -> Entry；同键不同 pk 可共存（非唯一索引）
        self._entries: dict[tuple[tuple, tuple], Entry] = {}

    def reset(self):
        self._entries.clear()

    @staticmethod
    def _ident(key: tuple, pk: tuple) -> tuple:
        return (key, pk)

    # ----------------------------------------------------------- 可见性
    def _visible(self, entry: Entry, xid: Optional[int]) -> bool:
        if entry.deleted:
            return False
        return entry.xid is None or entry.xid == xid

    # ----------------------------------------------------------- 安装/撤回
    def add(self, key, pk, xid, origin) -> tuple[Entry, tuple]:
        """安装一个事务私有索引项，返回 (项, undo记录)。"""
        ident = self._ident(key, pk)
        if ident in self._entries:
            # 同一项此前被本事务标记删除 -> 复活，记 MARK 类 undo
            old = self._entries[ident]
            if old.xid == xid and old.deleted:
                old.deleted = False
                old.xid = xid
                old.origin = origin
                return old, (UNDO_MARK, self, ident)
            raise RuntimeError(f"索引 {self.name} 重复安装 {ident}")
        entry = Entry(key=tuple(key), pk=tuple(pk), xid=xid, origin=origin)
        self._entries[ident] = entry
        return entry, (UNDO_ADD, self, ident)

    def mark_deleted(self, ident, xid, origin) -> tuple:
        """标记删除一个可见项，返回 undo 记录（记住标记前的 xid 与来源）。"""
        entry = self._entries[ident]
        if not self._visible(entry, xid):
            raise KeyError(ident)
        undo = (UNDO_MARK, self, ident, entry.xid, entry.origin)
        entry.deleted = True
        entry.xid = xid
        entry.origin = origin
        return undo

    @staticmethod
    def apply_undo(undo: tuple):
        """撤回一条 undo 记录。"""
        action, index, ident = undo[0], undo[1], undo[2]
        entry = index._entries[ident]
        if action == UNDO_ADD:
            del index._entries[ident]
        elif action == UNDO_MARK:
            entry.deleted = False
            entry.xid = undo[3]       # 恢复标记前的归属（已提交项为 None）
            entry.origin = undo[4]    # 恢复标记前的来源标签
        else:  # pragma: no cover
            raise AssertionError(action)

    def commit(self, xid: int):
        """提交：本事务安装/改动的项全部发布。"""
        for ident, entry in list(self._entries.items()):
            if entry.xid == xid:
                if entry.deleted:
                    # 本事务删除、且没有更老已提交版本可留 -> 物理摘除
                    del self._entries[ident]
                else:
                    entry.xid = None

    def rollback_xid(self, xid: int):
        """事务回滚：摘除该事务安装的项，复活它标记删除的项。"""
        for ident, entry in list(self._entries.items()):
            if entry.xid != xid:
                continue
            if entry.deleted:
                entry.deleted = False
                entry.xid = None      # 能被标记删除的可见项原本必为已提交项
            else:
                del self._entries[ident]

    # ----------------------------------------------------------- 查询
    def find(self, key, xid: Optional[int]) -> list[Entry]:
        key = tuple(key)
        return [
            e for (k, _pk), e in self._entries.items()
            if k == key and self._visible(e, xid)
        ]

    def find_pk(self, pk, xid: Optional[int]) -> list[Entry]:
        pk = tuple(pk)
        return [
            e for (_k, p), e in self._entries.items()
            if p == pk and self._visible(e, xid)
        ]

    def visible_entries(self, xid: Optional[int]):
        for e in self._entries.values():
            if self._visible(e, xid):
                yield e

    def dump(self, xid: Optional[int] = None) -> list[str]:
        out = []
        for e in sorted(self._entries.values(),
                        key=lambda e: (str(e.key), str(e.pk))):
            if not self._visible(e, xid):
                continue
            tag = "已提交" if e.xid is None else f"事务{e.xid}"
            out.append(f"{self.name}{list(e.key)} -> pk={list(e.pk)} [{tag}] ({e.origin})")
        return out
