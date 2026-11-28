"""约束检查：唯一性（随索引安装即时保证）与外键（立即/可延迟两档）。

外键检查的两个时机：
- check_statement_fks：语句结束时，对“本语句触及的行”做检查。
  NOT DEFERRABLE 的外键永远在这里检查；DEFERRABLE 仅当会话把该约束
  切到 IMMEDIATE 时才在这里检查。
- check_all_deferred：提交点对事务视角下两张表的*整个修改后状态*做
  全量校验，任何悬空引用都会让提交失败。

NULL 外键列跳过校验（标准 MATCH SIMPLE 语义）。
"""

from typing import Optional

from .errors import StatementError, CommitError
from .index import Index
from .rowstore import RowStore
from .table import Table


def _fk_key(row: dict, cols: tuple[str, ...]):
    if any(row.get(c) is None for c in cols):
        return None  # MATCH SIMPLE：含 NULL 不检查
    return tuple(row[c] for c in cols)


def parent_exists(
    engine, ref_table: str, ref_cols: tuple[str, ...], key: tuple, xid: int
) -> bool:
    """在事务 xid 的可见世界里，父键是否存在且未删除。"""
    table = engine.table(ref_table)
    idx = engine.unique_index_for(table, ref_cols)
    return bool(idx.find(key, xid))


def check_statement_fks(engine, xid: int, table: Table, touched_pks: set[tuple]):
    """语句结束检查：只看本语句动过的子行。"""
    rows: RowStore = engine.rows
    deferred_state = engine.session(xid).constraint_modes  # 约束名 -> 'IMMEDIATE'/'DEFERRED'
    for fk in table.foreign_keys:
        if fk.deferrable and deferred_state.get(fk.name, "DEFERRED") == "DEFERRED":
            continue  # 可延迟且处于延迟档：语句结束放行，哪怕暂时悬空
        for pk in touched_pks:
            snap = rows.get(table.name, pk, xid)
            if snap is None or snap.deleted:
                continue
            key = _fk_key(snap.data, fk.columns)
            if key is None:
                continue
            if not parent_exists(engine, fk.ref_table, fk.ref_columns, key, xid):
                mode = "NOT DEFERRABLE" if not fk.deferrable else "IMMEDIATE"
                raise StatementError(
                    f"外键 {fk.name}（{mode}）在语句结束被拒绝："
                    f"{table.name}{list(fk.columns)}={list(key)} 在父表 "
                    f"{fk.ref_table}{list(fk.ref_columns)} 中没有匹配行"
                )


def check_all_deferred(engine, xid: int) -> list[str]:
    """提交点全量校验，返回违规描述列表（空列表=通过）。"""
    rows: RowStore = engine.rows
    problems: list[str] = []
    for table in engine.tables.values():
        for fk in table.foreign_keys:
            for _pk, snap in rows.visible_rows(table.name, xid):
                key = _fk_key(snap.data, fk.columns)
                if key is None:
                    continue
                if not parent_exists(engine, fk.ref_table, fk.ref_columns, key, xid):
                    problems.append(
                        f"外键 {fk.name}：子表 {table.name} 的行 "
                        f"{ {c: snap.data[c] for c in table.pk} } 引用 "
                        f"{fk.ref_table}{list(fk.ref_columns)}={list(key)}，"
                        f"但提交视图里该父行不存在"
                    )
    return problems


def assert_commit(engine, xid: int):
    problems = check_all_deferred(engine, xid)
    if problems:
        raise CommitError(
            "提交点延迟约束校验失败，整个修改后状态存在 "
            f"{len(problems)} 处悬空引用：\n  - " + "\n  - ".join(problems)
        )


def check_parent_restrict(engine, xid: int, table: Table, pks: list[tuple]):
    """删除/改键父行前：RESTRICT —— 任何可见子行仍引用就拒绝。

    调用方已持有这些父行的 X 锁（锁是在这里之前获取的，因此跨连接的
    竞争删除会先在锁上排队，而不是绕过检查）。
    """
    rows: RowStore = engine.rows
    for child in engine.tables.values():
        for fk in child.foreign_keys:
            if fk.ref_table != table.name or fk.on_delete != "RESTRICT":
                continue
            child_idx: Index = engine.index_for(child, fk.columns)
            for pk in pks:
                parent = rows.get(table.name, pk, xid)
                if parent is None or parent.deleted:
                    continue
                key = tuple(parent.data[c] for c in fk.ref_columns)
                referencing = child_idx.find(key, xid)
                if referencing:
                    who = [list(e.pk) for e in referencing]
                    raise StatementError(
                        f"RESTRICT 拒绝删除父行 {table.name}{list(pk)}："
                        f"子表 {child.name} 仍有 {len(who)} 行引用它 {who}"
                    )
