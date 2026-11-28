"""引擎主体：会话/事务、DML 执行、两档外键校验、提交发布与回滚撤回。

并发模型：一把引擎大锁（RLock）串行化所有语句的临界区；行级 X 锁在
LockManager 的条件变量上等待。事务持锁到提交/回滚（简化 2PL），因此
跨连接删同一父行时，第二个连接会真实地阻塞在锁等待上。
"""

from dataclasses import dataclass, field
from typing import Any, Optional

from . import constraints
from .errors import CommitError, EngineError, StatementError
from .index import Index, UNDO_ADD, UNDO_MARK
from .locks import LockManager
from .parser import parse, SQLSyntaxError
from .rowstore import RowStore, StagedRow
from .table import Table


@dataclass
class Result:
    message: str = ""
    rows: list[dict] = field(default_factory=list)
    row_count: int = 0


@dataclass
class Session:
    name: str
    xid: int
    active: bool = False
    # 约束名 -> 'IMMEDIATE' / 'DEFERRED'（只对 DEFERRABLE 约束有意义）
    constraint_modes: dict[str, str] = field(default_factory=dict)
    # 索引 undo：(动作, Index, ident[, 旧xid])
    undo: list[tuple] = field(default_factory=list)
    # 行 undo：("ROW", 表名, StagedRow)
    row_undo: list[tuple] = field(default_factory=list)
    # 最近一次中止撤回的账本（演示用）
    last_abort: Optional[dict] = None


class Engine:
    def __init__(self, on_wait=None, lock_timeout: float = 60.0):
        self.tables: dict[str, Table] = {}
        self.indexes: list[Index] = []
        self.rows = RowStore()
        self._lock = __import__("threading").RLock()
        self.locks = LockManager(self._lock, on_wait=on_wait)
        self._xid_seq = 0
        self.sessions: dict[int, Session] = {}
        self.lock_timeout = lock_timeout

    # ------------------------------------------------------------ 建表
    def create_table(self, table: Table):
        with self._lock:
            self.tables[table.name] = table
            self.indexes.append(
                Index(table.name, table.pk, unique=True,
                      name=f"{table.name}_pk")
            )
            for uq in table.unique_keys:
                self.indexes.append(
                    Index(table.name, tuple(uq), unique=True,
                          name=f"{table.name}_uq_{'_'.join(uq)}")
                )
            for fk in table.foreign_keys:
                # 每个外键建一个非唯一二级索引，供 RESTRICT 反查与演示
                self.indexes.append(
                    Index(table.name, fk.columns, unique=False,
                          name=f"{table.name}_fk_{'_'.join(fk.columns)}")
                )

    def table(self, name: str) -> Table:
        if name not in self.tables:
            raise StatementError(f"未知表 {name}")
        return self.tables[name]

    def indexes_of(self, table: Table) -> list[Index]:
        return [i for i in self.indexes if i.table == table.name]

    def unique_index_for(self, table: Table, cols: tuple[str, ...]) -> Index:
        for i in self.indexes:
            if i.table == table.name and i.columns == tuple(cols) and i.unique:
                return i
        raise EngineError(f"找不到 {table.name}{list(cols)} 的唯一索引")

    def index_for(self, table: Table, cols: tuple[str, ...]) -> Index:
        for i in self.indexes:
            if i.table == table.name and i.columns == tuple(cols):
                return i
        raise EngineError(f"找不到 {table.name}{list(cols)} 的索引")

    # ------------------------------------------------------------ 会话
    def new_session(self, name: str) -> Session:
        with self._lock:
            self._xid_seq += 1
            sess = Session(name=name, xid=self._xid_seq)
            self.sessions[sess.xid] = sess
            return sess

    def session(self, xid: int) -> Session:
        return self.sessions[xid]

    # ------------------------------------------------------------ 种子数据
    def seed(self, table_name: str, data: dict):
        """直接写入已提交的初始数据（无事务、无 undo）。"""
        with self._lock:
            table = self.table(table_name)
            self._validate_not_null(table, data)
            pk = tuple(data[c] for c in table.pk)
            snap = StagedRow(data=dict(data), xid=None, committed=True)
            self.rows._bucket(table_name)[pk] = snap
            for idx in self.indexes_of(table):
                key = tuple(data[c] for c in idx.columns)
                idx.add(key, pk, xid=None, origin="种子数据")

    # ============================================================ 入口
    def execute(self, sess: Session, sql: str) -> Result:
        with self._lock:
            try:
                parsed = parse(sql)
            except SQLSyntaxError as e:
                raise StatementError(f"SQL 语法错误：{e}") from e

            verb = parsed.verb
            if verb == "BEGIN":
                if sess.active:
                    raise StatementError("事务已存在，不能重复 BEGIN")
                sess.active = True
                sess.undo.clear()
                sess.row_undo.clear()
                sess.last_abort = None
                return Result(message=f"{sess.name} 开启事务 xid={sess.xid}")

            if verb == "COMMIT":
                return self._commit(sess)
            if verb == "ROLLBACK":
                return self._rollback(sess, "显式 ROLLBACK")
            if verb == "SET":
                return self._set_constraints(sess, parsed)

            if not sess.active:
                raise StatementError("请先 BEGIN 开启事务（本引擎不自动提交）")

            return self._execute_dml(sess, parsed)

    # ------------------------------------------------------------ SET CONSTRAINTS
    def _set_constraints(self, sess: Session, parsed) -> Result:
        targets: list[str] = []
        if parsed.target == "ALL":
            targets = [
                fk.name for t in self.tables.values()
                for fk in t.foreign_keys if fk.deferrable
            ]
        else:
            fk = self._find_fk(parsed.target)
            if not fk.deferrable:
                raise StatementError(
                    f"约束 {parsed.target} 是 NOT DEFERRABLE，不能切换时机"
                )
            targets = [parsed.target]
        for name in targets:
            sess.constraint_modes[name] = parsed.mode
        # 切到 IMMEDIATE：立即对当前整个事务状态补做一次检查
        if parsed.mode == "IMMEDIATE":
            try:
                constraints.assert_commit(self, sess.xid)
            except CommitError as e:
                # 按语句级失败处理：事务保留，只报错（尚无新改动需要撤回）
                raise StatementError(
                    "SET CONSTRAINTS ... IMMEDIATE 触发即时校验失败：\n" + str(e)
                ) from e
        return Result(
            message=f"约束 {', '.join(targets)} 切换为 {parsed.mode}"
        )

    def _find_fk(self, name):
        for t in self.tables.values():
            for fk in t.foreign_keys:
                if fk.name == name:
                    return fk
        raise StatementError(f"未知约束 {name}")

    # ============================================================ DML
    def _execute_dml(self, sess: Session, parsed) -> Result:
        table = self.table(parsed.table)
        mark_u = len(sess.undo)
        mark_r = len(sess.row_undo)
        touched: set[tuple] = set()
        try:
            if parsed.verb == "INSERT":
                result = self._insert(sess, table, parsed, touched)
            elif parsed.verb == "DELETE":
                result = self._delete(sess, table, parsed, touched)
            elif parsed.verb == "UPDATE":
                result = self._update(sess, table, parsed, touched)
            elif parsed.verb == "SELECT":
                return self._select(sess, table, parsed)
            else:  # pragma: no cover
                raise StatementError(f"不支持的语句 {parsed.verb}")
            # 语句结束：立即档外键检查（只看本语句触及的子行）
            constraints.check_statement_fks(self, sess.xid, table, touched)
            return result
        except StatementError:
            self._abort_to_marker(sess, mark_u, mark_r)
            raise

    # ------------------------------------------------------------ INSERT
    def _insert(self, sess: Session, table: Table, parsed, touched) -> Result:
        cols = parsed.columns or [c.name for c in table.columns]
        if len(cols) != len(parsed.values):
            raise StatementError("INSERT 列数与值数不一致")
        row = {c.name: None for c in table.columns}
        for c, v in zip(cols, parsed.values):
            if not table.has_column(c):
                raise StatementError(f"表 {table.name} 没有列 {c}")
            row[c] = v
        self._validate_not_null(table, row)

        pk = tuple(row[c] for c in table.pk)
        # 先在本事务可见世界里判重，冲突直接拒绝、不留锁；确属新行再加锁
        existing = self.rows.get(table.name, pk, sess.xid)
        if existing is not None and not existing.deleted:
            raise StatementError(
                f"主键/唯一冲突：{table.name}{list(table.pk)}={list(pk)} 已存在"
            )
        self.locks.acquire_x(table.name, pk, sess.xid, timeout=self.lock_timeout)

        snap = self.rows.insert(table.name, pk, row, sess.xid)
        sess.row_undo.append(("ROW", table.name, snap))

        for idx in self.indexes_of(table):
            key = tuple(row[c] for c in idx.columns)
            if idx.unique and idx.find(key, sess.xid):
                raise StatementError(
                    f"唯一索引 {idx.name} 冲突：键 {list(key)} 已存在"
                )
            _entry, undo = idx.add(key, pk, sess.xid, origin="INSERT")
            sess.undo.append(undo)
        touched.add(pk)
        return Result(message=f"插入 1 行 {table.name}{list(pk)}", row_count=1)

    # ------------------------------------------------------------ DELETE
    def _match_pks(self, sess: Session, table: Table, where) -> list[tuple]:
        out = []
        for col, _v in where:
            if not table.has_column(col):
                raise StatementError(f"表 {table.name} 没有列 {col}")
        for pk, snap in self.rows.visible_rows(table.name, sess.xid):
            if all(snap.data.get(col) == val for col, val in where):
                out.append(pk)
        return sorted(out)

    def _delete(self, sess: Session, table: Table, parsed, touched) -> Result:
        pks = self._match_pks(sess, table, parsed.where)
        for pk in pks:  # 排序后加锁，避免交叉等待
            self.locks.acquire_x(table.name, pk, sess.xid, timeout=self.lock_timeout)
        # 父行 RESTRICT 检查（此时锁已在手，竞争事务排在我们后面）
        constraints.check_parent_restrict(self, sess.xid, table, pks)
        for pk in pks:
            snap = self.rows.stage_delete(table.name, pk, sess.xid)
            sess.row_undo.append(("ROW", table.name, snap))
            for idx in self.indexes_of(table):
                for entry in idx.find_pk(pk, sess.xid):
                    ident = (entry.key, entry.pk)
                    undo = idx.mark_deleted(ident, sess.xid, origin="DELETE")
                    sess.undo.append(undo)
            touched.add(pk)
        return Result(message=f"删除 {len(pks)} 行", row_count=len(pks))

    # ------------------------------------------------------------ UPDATE
    def _update(self, sess: Session, table: Table, parsed, touched) -> Result:
        for col, _v in parsed.assignments:
            if not table.has_column(col):
                raise StatementError(f"表 {table.name} 没有列 {col}")
            if col in table.pk:
                raise StatementError(
                    "本引擎不支持更新主键列（请用删除+插入重写）"
                )
        pks = self._match_pks(sess, table, parsed.where)
        for pk in pks:
            self.locks.acquire_x(table.name, pk, sess.xid, timeout=self.lock_timeout)

        # 若改到被引用的父键列，先做 RESTRICT（演示 schema 下不会走到）
        referenced_cols = {
            c for t in self.tables.values() for fk in t.foreign_keys
            if fk.ref_table == table.name for c in fk.ref_columns
        }
        if any(col in referenced_cols for col, _ in parsed.assignments):
            constraints.check_parent_restrict(self, sess.xid, table, pks)

        affected_indexes = [
            idx for idx in self.indexes_of(table)
            if any(col in idx.columns for col, _ in parsed.assignments)
        ]
        count = 0
        for pk in pks:
            old = self.rows.get(table.name, pk, sess.xid)
            new_data = dict(old.data)
            for col, val in parsed.assignments:
                new_data[col] = val
            self._validate_not_null(table, new_data)

            # 受影响索引的唯一性预检
            for idx in affected_indexes:
                if not idx.unique:
                    continue
                new_key = tuple(new_data[c] for c in idx.columns)
                for e in idx.find(new_key, sess.xid):
                    if e.pk != pk:
                        raise StatementError(
                            f"唯一索引 {idx.name} 冲突：键 {list(new_key)} 已被 "
                            f"pk={list(e.pk)} 占用"
                        )

            snap = self.rows.stage_update(table.name, pk, new_data, sess.xid)
            sess.row_undo.append(("ROW", table.name, snap))
            for idx in affected_indexes:
                old_key = tuple(old.data[c] for c in idx.columns)
                new_key = tuple(new_data[c] for c in idx.columns)
                if old_key == new_key:
                    continue
                undo_del = idx.mark_deleted(
                    (old_key, pk), sess.xid, origin="UPDATE SET(旧)"
                )
                sess.undo.append(undo_del)
                _e, undo_add = idx.add(
                    new_key, pk, sess.xid, origin="UPDATE SET(新)"
                )
                sess.undo.append(undo_add)
            touched.add(pk)
            count += 1
        return Result(message=f"更新 {count} 行", row_count=count)

    # ------------------------------------------------------------ SELECT
    def _select(self, sess: Session, table: Table, parsed) -> Result:
        rows = []
        for _pk, snap in self.rows.visible_rows(table.name, sess.xid):
            if all(snap.data.get(col) == val for col, val in parsed.where):
                rows.append(dict(snap.data))
        rows.sort(key=lambda r: tuple(r[c] for c in table.pk))
        return Result(message=f"命中 {len(rows)} 行", rows=rows, row_count=len(rows))

    # ------------------------------------------------------------ 校验工具
    @staticmethod
    def _validate_not_null(table: Table, row: dict):
        for col in table.columns:
            if not col.nullable and row.get(col.name) is None:
                raise StatementError(
                    f"非空约束：表 {table.name} 的列 {col.name} 不能为 NULL"
                )

    # ============================================================ 提交/回滚
    def _commit(self, sess: Session) -> Result:
        if not sess.active:
            raise StatementError("没有进行中的事务")
        try:
            constraints.assert_commit(self, sess.xid)
        except CommitError:
            # 提交点失败：整体回滚后把原异常抛给调用方
            self._abort_to_marker(sess, 0, 0, reason="提交失败整体回滚")
            sess.active = False
            self.locks.release_all(sess.xid)
            raise
        # 全部约束通过 -> 发布
        self.rows.publish(sess.xid)
        for idx in self.indexes:
            idx.commit(sess.xid)
        self.locks.release_all(sess.xid)
        sess.undo.clear()
        sess.row_undo.clear()
        sess.active = False
        return Result(message=f"{sess.name} 事务 {sess.xid} 提交成功")

    def _rollback(self, sess: Session, reason: str) -> Result:
        if not sess.active:
            raise StatementError("没有进行中的事务")
        self._abort_to_marker(sess, 0, 0, reason=reason)
        self.locks.release_all(sess.xid)
        sess.active = False
        return Result(message=f"{sess.name} 事务 {sess.xid} 已回滚（{reason}）")

    # ============================================================ 撤回账本
    def _describe_index_undo(self, undo) -> str:
        action, idx, ident = undo[0], undo[1], undo[2]
        key, pk = ident
        if action == UNDO_ADD:
            return f"摘除 ADD 项：{idx.name}{list(key)} → pk={list(pk)}"
        return f"复活 MARK_DEL 项：{idx.name}{list(key)} → pk={list(pk)}"
    def _describe_row_undo(self, row_undo) -> str:
        _tag, table, snap = row_undo
        table_obj = self.table(table)
        pk = tuple(snap.data[c] for c in table_obj.pk)
        kind = "墓碑(DELETE)" if snap.deleted else "插入/更新版本"
        return f"弹出暂存{kind}：{table} pk={list(pk)}"

    def _abort_to_marker(self, sess: Session, mark_u: int, mark_r: int,
                         reason: str = "语句被拒绝"):
        """撤回 marker 之后的全部索引项与行改动，留下可读账本。"""
        index_ledger = [self._describe_index_undo(u) for u in sess.undo[mark_u:]]
        row_ledger = [self._describe_row_undo(u) for u in sess.row_undo[mark_r:]]

        # 逆序撤回索引项
        for undo in reversed(sess.undo[mark_u:]):
            Index.apply_undo(undo)
        # 逆序弹出行快照
        for row_undo in reversed(sess.row_undo[mark_r:]):
            _tag, _table, snap = row_undo
            self.rows.restore(snap)

        del sess.undo[mark_u:]
        del sess.row_undo[mark_r:]
        sess.last_abort = {
            "reason": reason,
            "index": index_ledger,
            "rows": row_ledger,
        }

    # ============================================================ 调试输出
    def dump_indexes(self, xid: Optional[int] = None) -> list[str]:
        out = []
        for idx in self.indexes:
            out.extend(idx.dump(xid))
        return sorted(out)

    def dump_table(self, name: str, xid: Optional[int] = None) -> list[dict]:
        table = self.table(name)
        rows = [dict(s.data) for _pk, s in self.rows.visible_rows(name, xid)]
        rows.sort(key=lambda r: str(tuple(r[c] for c in table.pk)))
        return rows
