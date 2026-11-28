# 小型关系引擎：可延迟约束（DEFERRABLE）与两连接交错

纯 Python 标准库实现的教学型关系引擎，演示四件事：

1. **可延迟外键**：相互引用的两张表能在同一事务里调整，语句结束时允许
   暂时缺引用（悬空），提交点必须对整个修改后的状态做全量校验；
2. **三种结局的明确区分**：语句拒绝（`StatementError`）、提交冲突
   （`CommitError`）、真正成功；
3. **失败时的索引项撤回账本**：每条 ADD / MARK_DEL 都有 undo，失败后
   逐条“摘除 / 复活”，并打印可读账本；
4. **真实的跨连接交错**：两个线程（两个连接）竞争同一父行，第二个连接
   在行级 X 锁上真实阻塞，由条件变量 + 引擎回调保证交错是确定性的。

## 运行

```bash
python3 -I demo/run_demo.py            # 三个场景的完整交错演示
python3 -I -m unittest discover -s tests -v   # 16 个语义单元测试
```

`-I`（隔离模式）下也能运行：脚本会把仓库根目录自行加入 `sys.path`。

## 库结构（demo/schema.py）

```
departments(dept_id PK, dept_name, head_emp_id)
               head_emp_id ──► employees.emp_id      [fk_dept_head, DEFERRABLE INITIALLY DEFERRED]
employees(emp_id PK, emp_name, dept_id)
               dept_id      ──► departments.dept_id  [fk_emp_dept, DEFERRABLE INITIALLY DEFERRED]
audit_log(entry_id PK, entry_dept_id)
               entry_dept_id ──► departments.dept_id [fk_audit_dept, NOT DEFERRABLE]
```

两张主表互相引用——鸡生蛋问题正是可延迟约束存在的理由。`audit_log`
挂一条 NOT DEFERRABLE 外键，用来展示语句结束即拒绝的行为。

## 引擎架构

| 模块 | 职责 |
| --- | --- |
| `relengine/table.py` | 表、列、外键元数据（deferrable / initial_deferred / on_delete） |
| `relengine/rowstore.py` | 行存储：每个主键一条快照链，事务私有快照压栈，提交发布、回滚弹栈 |
| `relengine/index.py` | 主键/唯一/外键索引；事务私有项带 xid，安装即写 undo（ADD / MARK_DEL） |
| `relengine/locks.py` | 行级 X 锁，条件变量建在**引擎大锁**上，等待时让出临界区 |
| `relengine/constraints.py` | 语句结束检查（仅触及行）与提交点全量校验、父行 RESTRICT |
| `relengine/engine.py` | 会话/事务、DML、撤回账本、提交发布与整体回滚 |
| `relengine/parser.py` | 演示所需 SQL 子集的分词/解析 |

### 两个检查时机

- **语句结束**（`check_statement_fks`）：NOT DEFERRABLE 外键、以及会话内
  被 `SET CONSTRAINTS ... IMMEDIATE` 切到立即档的可延迟外键，只检查本语句
  触及的子行。失败 → 仅回滚这条语句，事务保持存活。
- **提交点**（`assert_commit`）：无视触及范围，对事务视角下全部表的整个
  修改后状态做全量校验。任何悬空引用 → `CommitError`，事务整体回滚。

NULL 外键列按 MATCH SIMPLE 语义跳过校验。

### 索引项的生命周期与撤回

```
语句执行中：INSERT/UPDATE 立即安装私有索引项（xid=本事务），同时写 undo
   语句结束检查失败 ──► 按 undo 逆序撤回：ADD 摘除、MARK_DEL 复活（含旧 xid/来源）
   提交点校验失败   ──► 撤回整个事务的全部 undo，行快照弹栈，行锁释放
   提交成功         ──► 私有项 xid 清空转为已提交，对所有连接可见
```

`Connection.sess.last_abort` 保存最近一次失败的撤回账本，演示脚本会逐条打印。

### 并发模型

一把引擎大锁（RLock）串行化所有临界区；行锁的条件变量就建在这把锁上，
因此 `wait()` 会真正让出引擎，等待中的连接不会挡住持锁连接推进。锁持有
到事务结束（简化 2PL）。`LockManager.on_wait` 回调在进入等待的瞬间触发，
演示脚本用它配合 `threading.Event` 钉出确定性交错，而不是靠 `sleep` 碰运气。

## 三个场景

### 场景一：语句拒绝（单连接）

- 主键冲突、NOT DEFERRABLE 外键悬空都在语句结束被拒，事务不死；
- 可延迟外键的悬空 INSERT 在语句结束放行，私有索引项已安装但仅本事务可见；
- `SET CONSTRAINTS fk_emp_dept IMMEDIATE` 立即对当前状态补检，把悬空引用
  当场拒绝（事务仍存活）。

### 场景二：提交冲突（两连接）

```
连接A: BEGIN; UPDATE departments ... (持 departments(1) 的 X 锁)
连接B: BEGIN; DELETE 同一父行 ──► 真实阻塞在行锁上（回调确认）
连接A: UPDATE employees SET dept_id=8（悬空，延迟档放行）
连接A: COMMIT ──► 提交点全量校验失败：dept_id=8 无父行 → 整体回滚、放锁
连接B: 被唤醒 → RESTRICT 检查：employees(1) 仍引用 D1 → 语句拒绝 → ROLLBACK
```

### 场景三：真正成功（两连接）

```
连接A: BEGIN; UPDATE departments ... (持锁，B 的 DELETE 阻塞)
连接A: 插入互相引用的新部门 D2 / 新员工 E2，把 E1 并入 D2，闭合引用环
连接A: COMMIT ──► 全量校验通过，索引项发布为已提交
连接B: 唤醒拿到锁 → D1 已无子行引用，RESTRICT 放行 → DELETE + COMMIT 成功
```

## 设计取舍（教学范围）

- 内存引擎、单进程多线程；没有 WAL/崩溃恢复，提交即改内存可见性；
- 不支持更新主键列（用删除+插入重写）；
- 外键仅实现 RESTRICT 与 MATCH SIMPLE；
- 隔离级别上，事务内快照对其他连接不可见，行锁持有到事务结束（2PL），
  足以演示提交点校验与写-写阻塞，但不等同于完整的 MVCC/SI 实现。
