"""可运行的交错样例：可延迟约束 × 两连接竞争同一父行。

运行：python3 -I demo/run_demo.py

三个场景，刻意把三种结局区分开：
  场景一（单连接）语句拒绝：立即档约束在语句结束就拒绝，事务不死，
                            被撤回的只是这条语句安装的索引项；
  场景二（两连接）提交冲突：A 的悬空引用在语句结束被放行，B 删同一父行
                            真实阻塞在 A 的行锁上；A 提交点全量校验失败，
                            整体回滚；B 醒来后撞上 RESTRICT 也被拒绝；
  场景三（两连接）真正成功：可延迟约束让互相引用的新部门/新员工在同一
                            事务里落地；A 提交后 B 才拿到锁删掉旧父行。
"""

import os
import sys
import threading
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relengine import Engine, StatementError, CommitError, LockTimeoutError
from relengine.session import Connection
from demo.schema import build_schema, seed

# 多线程演示：保证一段输出（SQL + 结果/错误）原子打印，不被另一线程切断
PRINT_LOCK = threading.Lock()


def log(msg=""):
    with PRINT_LOCK:
        print(msg)


# ---------------------------------------------------------------- 输出工具
def banner(title):
    with PRINT_LOCK:
        print("\n" + "=" * 78)
        print(title)
        print("=" * 78)


def step(conn, sql, expect=None):
    """先执行（不持打印锁，避免与引擎行锁形成锁序反转），再原子打印。"""
    who = f"[{conn.name}]"
    try:
        res = conn.execute(sql)
    except StatementError as e:
        with PRINT_LOCK:
            print(f"\n{who} SQL> {sql}")
            print(f"{who} ✗ 语句拒绝 StatementError: {e}")
            if expect:
                print(f"{who} 预期: {expect}")
        raise
    except CommitError as e:
        with PRINT_LOCK:
            print(f"\n{who} SQL> {sql}")
            print(f"{who} ✗ 提交冲突 CommitError: {e}")
            if expect:
                print(f"{who} 预期: {expect}")
        raise
    except LockTimeoutError as e:
        with PRINT_LOCK:
            print(f"\n{who} SQL> {sql}")
            print(f"{who} ✗ 锁超时 LockTimeoutError: {e}")
        raise
    with PRINT_LOCK:
        print(f"\n{who} SQL> {sql}")
        if res.message:
            print(f"{who} 结果: {res.message}")
        if res.rows:
            print(f"{who} 结果集:")
            for row in res.rows:
                print(f"        {row}")
        if expect:
            print(f"{who} 预期: {expect}")
    return res


def expect_fail(conn, sql, label):
    """执行一条预期失败的语句，捕获错误，不让线程崩掉。"""
    try:
        step(conn, sql, expect=label)
    except StatementError:
        pass
    except CommitError:
        pass


def show_ledger(conn):
    info = conn.sess.last_abort
    with PRINT_LOCK:
        if not info:
            print(f"[{conn.name}] （没有撤回记录）")
            return
        print(f"[{conn.name}] 撤回账本（{info['reason']}）：")
        print("  索引项：")
        if info["index"]:
            for line in info["index"]:
                print(f"    - {line}")
        else:
            print("    - （本语句未安装/删除索引项）")
        print("  行版本：")
        if info["rows"]:
            for line in info["rows"]:
                print(f"    - {line}")
        else:
            print("    - （无）")


def dump_state(engine, xid=None, tag=""):
    with PRINT_LOCK:
        print(f"\n----- 索引快照 {tag}-----")
        for line in engine.dump_indexes(xid):
            print("  " + line)
        print(f"----- 表数据 {tag}-----")
        for name in ("departments", "employees", "audit_log"):
            print(f"  {name}: {engine.dump_table(name, xid)}")
        locks = engine.locks.dump()
        print("----- 行锁 -----")
        if locks:
            for line in locks:
                print("  " + line)
        else:
            print("  （无持锁）")


# ---------------------------------------------------------------- 步调同步
class Sync:
    """用 Event 把两个线程钉成确定性的交错。"""

    def __init__(self, engine):
        self.b_waiting = threading.Event()   # B 已进入锁等待
        self.b_done = threading.Event()      # B 线程整体结束

        def on_wait(kind, key, xid):
            if kind == "lock-wait":
                log(f"[引擎回调] 事务 {xid} 在 {key[0]} pk={list(key[1])} "
                    f"的行锁上进入等待 → 通知主线程")
                self.b_waiting.set()

        engine.locks.on_wait = on_wait


# ================================================================= 场景一
def scenario_1(engine):
    banner("场景一：语句拒绝（立即档约束，事务保持存活；只撤回本语句的索引项）")
    a = Connection(engine, "连接A")

    step(a, "BEGIN")
    expect_fail(
        a,
        "INSERT INTO employees VALUES (1, '重复主键', 1)",
        "主键冲突，语句结束即拒绝",
    )
    show_ledger(a)

    expect_fail(
        a,
        "INSERT INTO audit_log VALUES (10, 99)",
        "NOT DEFERRABLE 外键：语句结束检查，父部门 99 不存在",
    )
    show_ledger(a)

    # 可延迟外键在 DEFERRED 档：悬空引用在语句结束被放行
    step(a, "INSERT INTO employees VALUES (7, '暂时悬空', 8)",
         expect="DEFERRABLE INITIALLY DEFERRED：语句结束允许缺引用")
    log("\n[连接A] 注意：悬空行的索引项已经安装，但仅本事务可见")
    dump_state(engine, xid=a.xid, tag=f"(事务 {a.xid} 视角) ")

    # 切到 IMMEDIATE：立刻对整个事务状态补检，现有悬空引用被当场拒绝
    expect_fail(
        a,
        "SET CONSTRAINTS fk_emp_dept IMMEDIATE",
        "切换立即档触发即时校验，悬空引用被拒（事务仍存活）",
    )

    step(a, "ROLLBACK", expect="主动回滚，场景一结束")
    dump_state(engine, tag="(回滚后，全体连接视角) ")


# ================================================================= 场景二
def scenario_2(engine):
    banner("场景二：提交冲突（B 真实阻塞在 A 的行锁上；A 提交点失败整体回滚）")
    a = Connection(engine, "连接A")
    b = Connection(engine, "连接B")
    sync = Sync(engine)

    def thread_b():
        try:
            step(b, "BEGIN")
            # 与 A 竞争同一父行 departments(1)；A 已持 X 锁 → 阻塞
            step(b, "DELETE FROM departments WHERE dept_id = 1",
                 expect="A 未提交前在此阻塞；A 回滚放行后撞上 RESTRICT")
        except StatementError:
            show_ledger(b)
            step(b, "ROLLBACK")
        except LockTimeoutError as e:
            log(f"[连接B] 锁超时（演示步调异常）: {e}")
        except Exception:
            traceback.print_exc()
        finally:
            sync.b_done.set()

    step(a, "BEGIN")
    # 先拿到父行 departments(1) 的 X 锁（只改普通列，不动被引用键）
    step(a, "UPDATE departments SET dept_name = 'D1-改名' WHERE dept_id = 1")
    log("\n[连接A] 已持有 departments(1) 的 X 锁")

    t = threading.Thread(target=thread_b, name="连接B线程", daemon=True)
    t.start()
    sync.b_waiting.wait(timeout=5)
    log("\n[主线程] 已确认 B 卡在锁等待，A 继续制造悬空引用 …")

    # 可延迟外键：把员工改到不存在的部门 8，语句结束放行
    step(a, "UPDATE employees SET dept_id = 8 WHERE emp_id = 1",
         expect="延迟档：语句结束允许，索引项已换键但仅 A 可见")
    dump_state(engine, xid=a.xid, tag=f"(事务 {a.xid} 视角，提交前) ")

    expect_fail(a, "COMMIT", "提交点全量校验：dept_id=8 无父行 → 提交冲突")
    log(f"[连接A] 事务存活标志（应为 False）: active={a.sess.active}")
    show_ledger(a)
    log("[连接A] 锁已随回滚释放，B 即将被唤醒 …")

    sync.b_done.wait(timeout=10)
    t.join(timeout=5)
    dump_state(engine, tag="(场景二结束，全体连接视角) ")


# ================================================================= 场景三
def scenario_3(engine):
    banner("场景三：真正成功（同一事务内落地互相引用；B 在 A 提交后才删到旧父行）")
    a = Connection(engine, "连接A")
    b = Connection(engine, "连接B")
    sync = Sync(engine)

    def thread_b():
        try:
            step(b, "BEGIN")
            step(b, "DELETE FROM departments WHERE dept_id = 1",
                 expect="A 持锁期间阻塞；A 提交后拿到锁并删除")
        except (StatementError, LockTimeoutError) as e:
            log(f"[连接B] 意外失败: {e}")
        except Exception:
            traceback.print_exc()
        finally:
            sync.b_done.set()

    step(a, "BEGIN")
    step(a, "UPDATE departments SET dept_name = 'D1-改名' WHERE dept_id = 1",
         expect="先持有 departments(1) 的 X 锁")

    t = threading.Thread(target=thread_b, name="连接B线程", daemon=True)
    t.start()
    sync.b_waiting.wait(timeout=5)
    log("\n[主线程] B 已阻塞。A 在同一事务里把互相引用的新部门/新员工补齐 …")

    # 鸡生蛋：两条 INSERT 各自悬空，延迟档语句结束全部放行
    step(a, "INSERT INTO departments VALUES (2, 'D2', NULL)",
         expect="新部门，负责人暂空（可延迟）")
    step(a, "INSERT INTO employees VALUES (2, 'E2', 2)",
         expect="新员工引用新部门 D2；此刻 D2 已在本事务内可见")
    # 旧员工 E1 也并入 D2，保证旧父行 D1 最后无人引用（B 才能删掉它）
    step(a, "UPDATE employees SET dept_id = 2 WHERE emp_id = 1",
         expect="E1 并入 D2：employees_fk_dept_id 索引项换键 1→2")
    # 闭合环：旧部门 D1 的负责人改指向新员工 E2
    step(a, "UPDATE departments SET head_emp_id = 2 WHERE dept_id = 1",
         expect="互相引用在事务内闭合，提交点将整体通过")
    dump_state(engine, xid=a.xid, tag=f"(事务 {a.xid} 视角，提交前) ")

    step(a, "COMMIT", expect="全量校验通过：没有任何悬空引用 → 真正成功")
    log("[连接A] 提交完成，行锁释放，B 被唤醒 …")

    sync.b_done.wait(timeout=10)
    t.join(timeout=5)
    # B 醒来后 D1 已无任何子行引用，RESTRICT 放行，删除落地
    step(b, "COMMIT", expect="B 的删除提交成功")
    dump_state(engine, tag="(场景三结束，全体连接视角) ")


# ---------------------------------------------------------------- 主流程
def fresh_engine():
    engine = Engine()
    build_schema(engine)
    seed(engine)
    return engine


def main():
    print("#" * 78)
    print("# 小型关系引擎：DEFERRABLE 约束 / 语句级撤回 / 提交点全量校验 / 行锁交错")
    print("#" * 78)

    e1 = fresh_engine()
    print("\n初始已提交状态：")
    dump_state(e1, tag="(初始) ")
    scenario_1(e1)

    scenario_2(fresh_engine())
    scenario_3(fresh_engine())

    banner("全部场景结束")
    print("三种结局回顾：")
    print("  1. 语句拒绝 —— 立即档（NOT DEFERRABLE / 主键 / 唯一）语句结束即报错，")
    print("     事务不中止，undo 账本里的索引项被逐条撤回；")
    print("  2. 提交冲突 —— 延迟档放行悬空引用到提交点，全量校验失败后整体回滚，")
    print("     事务内安装/换键/墓碑的索引项全部撤回，行锁释放；")
    print("  3. 真正成功 —— 互相引用在同一事务内闭合后提交发布，等待中的竞争事务")
    print("     拿到锁并完成自己的删除。")


if __name__ == "__main__":
    main()
