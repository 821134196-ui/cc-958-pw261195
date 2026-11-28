"""引擎语义单元测试：延迟/立即约束、撤回账本、提交发布、行锁交错。"""

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relengine import CommitError, LockTimeoutError, StatementError
from relengine.session import Connection
from demo.schema import build_schema, seed


def new_engine():
    from relengine import Engine
    eng = Engine(lock_timeout=5)
    build_schema(eng)
    seed(eng)
    return eng


class DeferredConstraintTests(unittest.TestCase):
    def setUp(self):
        self.eng = new_engine()
        self.a = Connection(self.eng, "A")

    def test_dangling_allowed_at_statement_boundary(self):
        self.a.execute("BEGIN")
        res = self.a.execute("INSERT INTO employees VALUES (7, '悬空', 8)")
        self.assertEqual(res.row_count, 1)
        # 本事务可见，其他连接不可见
        b = Connection(self.eng, "B")
        self.assertEqual(len(self.eng.dump_table("employees", self.a.xid)), 2)
        self.assertEqual(len(self.eng.dump_table("employees", b.xid)), 1)

    def test_commit_rejects_dangling_and_rolls_back_everything(self):
        self.a.execute("BEGIN")
        self.a.execute("INSERT INTO employees VALUES (7, '悬空', 8)")
        with self.assertRaises(CommitError):
            self.a.execute("COMMIT")
        self.assertFalse(self.a.sess.active)
        # 全部撤回：只剩种子行，索引项也没了
        self.assertEqual(len(self.eng.dump_table("employees")), 1)
        dumped = "\n".join(self.eng.dump_indexes())
        self.assertNotIn("[8]", dumped)
        self.assertEqual(self.eng.locks.dump(), [])

    def test_mutual_reference_in_one_transaction_commits(self):
        self.a.execute("BEGIN")
        self.a.execute("INSERT INTO departments VALUES (2, 'D2', NULL)")
        self.a.execute("INSERT INTO employees VALUES (2, 'E2', 2)")
        self.a.execute("UPDATE departments SET head_emp_id = 2 WHERE dept_id = 2")
        self.a.execute("COMMIT")
        depts = {r["dept_id"]: r for r in self.eng.dump_table("departments")}
        emps = {r["emp_id"]: r for r in self.eng.dump_table("employees")}
        self.assertEqual(depts[2]["head_emp_id"], 2)
        self.assertEqual(emps[2]["dept_id"], 2)
        # 发布后全部是已提交项
        self.assertTrue(all("[已提交]" in line for line in self.eng.dump_indexes()))

    def test_null_fk_column_skips_check(self):
        self.a.execute("BEGIN")
        # head_emp_id 可空：NULL 不参与外键校验，提交必须通过
        self.a.execute("INSERT INTO departments VALUES (3, 'D3', NULL)")
        self.a.execute("COMMIT")
        self.assertEqual(len(self.eng.dump_table("departments")), 2)


class ImmediateConstraintTests(unittest.TestCase):
    def setUp(self):
        self.eng = new_engine()
        self.a = Connection(self.eng, "A")

    def test_not_deferrable_fk_rejected_at_statement_end(self):
        self.a.execute("BEGIN")
        with self.assertRaises(StatementError):
            self.a.execute("INSERT INTO audit_log VALUES (10, 99)")
        # 事务仍然活着，且失败语句的索引项已撤回
        self.assertTrue(self.a.sess.active)
        self.assertEqual(self.eng.dump_table("audit_log", self.a.xid), [])
        ledger = self.a.sess.last_abort
        self.assertEqual(len(ledger["index"]), 2)   # pk 项 + fk 项
        self.assertTrue(all("摘除" in x for x in ledger["index"]))
        # 事务还能继续成功提交
        self.a.execute("ROLLBACK")

    def test_statement_abort_does_not_touch_earlier_statement(self):
        self.a.execute("BEGIN")
        self.a.execute("INSERT INTO departments VALUES (5, 'D5', NULL)")
        with self.assertRaises(StatementError):
            self.a.execute("INSERT INTO audit_log VALUES (11, 99)")
        # 前一条语句的成果保留
        depts = self.eng.dump_table("departments", self.a.xid)
        self.assertIn(5, [r["dept_id"] for r in depts])
        self.a.execute("ROLLBACK")

    def test_set_constraints_immediate_checks_current_state(self):
        self.a.execute("BEGIN")
        self.a.execute("INSERT INTO employees VALUES (7, '悬空', 8)")
        with self.assertRaises(StatementError):
            self.a.execute("SET CONSTRAINTS fk_emp_dept IMMEDIATE")
        self.assertTrue(self.a.sess.active)
        # 切回 DEFERRED 不再报错
        self.a.execute("SET CONSTRAINTS fk_emp_dept DEFERRED")
        self.a.execute("ROLLBACK")

    def test_not_deferrable_constraint_cannot_be_switched(self):
        self.a.execute("BEGIN")
        with self.assertRaises(StatementError):
            self.a.execute("SET CONSTRAINTS fk_audit_dept DEFERRED")
        self.a.execute("ROLLBACK")

    def test_primary_key_conflict(self):
        self.a.execute("BEGIN")
        with self.assertRaises(StatementError):
            self.a.execute("INSERT INTO employees VALUES (1, '重复', 1)")
        self.assertTrue(self.a.sess.active)
        self.a.execute("ROLLBACK")


class IndexUndoTests(unittest.TestCase):
    def setUp(self):
        self.eng = new_engine()
        self.a = Connection(self.eng, "A")

    def test_update_key_swap_restored_on_rollback(self):
        self.a.execute("BEGIN")
        self.a.execute("UPDATE employees SET dept_id = 8 WHERE emp_id = 1")
        # 提交失败 -> 旧键项复活、新键项摘除
        with self.assertRaises(CommitError):
            self.a.execute("COMMIT")
        fk_lines = [l for l in self.eng.dump_indexes()
                    if "employees_fk" in l]
        self.assertEqual(len(fk_lines), 1)
        self.assertIn("dept_id[1]", fk_lines[0])
        self.assertNotIn("dept_id[8]", "\n".join(fk_lines))

    def test_delete_marks_then_rollback_revives(self):
        self.a.execute("BEGIN")
        # 删 D1 前先搬走唯一子行 E1，避开 employees -> departments 的 RESTRICT
        self.a.execute("INSERT INTO departments VALUES (2, 'D2', NULL)")
        self.a.execute("UPDATE employees SET dept_id = 2 WHERE emp_id = 1")
        self.a.execute("DELETE FROM departments WHERE dept_id = 1")
        self.assertEqual(
            [r["dept_id"] for r in self.eng.dump_table("departments", self.a.xid)],
            [2],
        )
        self.a.execute("ROLLBACK")
        self.assertEqual(
            [r["dept_id"] for r in self.eng.dump_table("departments")], [1]
        )
        # 索引项复活且仍是已提交状态
        self.assertIn("[已提交]", "\n".join(self.eng.dump_indexes()))


class RestrictTests(unittest.TestCase):
    def setUp(self):
        self.eng = new_engine()
        self.a = Connection(self.eng, "A")

    def test_restrict_blocks_referenced_parent_delete(self):
        self.a.execute("BEGIN")
        with self.assertRaises(StatementError):
            self.a.execute("DELETE FROM departments WHERE dept_id = 1")
        self.assertTrue(self.a.sess.active)
        self.assertEqual(len(self.eng.dump_table("departments", self.a.xid)), 1)
        self.a.execute("ROLLBACK")

    def test_delete_allowed_once_children_move_away(self):
        self.a.execute("BEGIN")
        self.a.execute("INSERT INTO departments VALUES (2, 'D2', NULL)")
        self.a.execute("UPDATE employees SET dept_id = 2 WHERE emp_id = 1")
        self.a.execute("DELETE FROM departments WHERE dept_id = 1")
        # 提交点全量校验通过
        self.a.execute("COMMIT")
        self.assertEqual(
            [r["dept_id"] for r in self.eng.dump_table("departments")], [2]
        )


class ConcurrentLockTests(unittest.TestCase):
    def test_second_connection_blocks_then_hits_restrict(self):
        eng = new_engine()
        a = Connection(eng, "A")
        b = Connection(eng, "B")
        waiting = threading.Event()
        eng.locks.on_wait = lambda kind, key, xid: waiting.set()

        a.execute("BEGIN")
        a.execute("UPDATE departments SET dept_name = 'X' WHERE dept_id = 1")

        errors = []

        def worker():
            try:
                b.execute("BEGIN")
                b.execute("DELETE FROM departments WHERE dept_id = 1")
                b.execute("COMMIT")
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(waiting.wait(5), "B 应当真实进入锁等待")
        # B 还在等的时候，父行仍在、锁仍归 A
        self.assertEqual(eng.locks.holder_of("departments", (1,)), a.xid)

        a.execute("ROLLBACK")  # 放锁
        t.join(10)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], StatementError)
        self.assertIn("RESTRICT", str(errors[0]))

    def test_second_connection_succeeds_after_commit(self):
        eng = new_engine()
        a = Connection(eng, "A")
        b = Connection(eng, "B")
        waiting = threading.Event()
        eng.locks.on_wait = lambda kind, key, xid: waiting.set()

        a.execute("BEGIN")
        a.execute("UPDATE departments SET dept_name = 'X' WHERE dept_id = 1")

        result = {}

        def worker():
            b.execute("BEGIN")
            b.execute("DELETE FROM departments WHERE dept_id = 1")
            result["deleted"] = True
            b.execute("COMMIT")

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(waiting.wait(5))
        # A 回滚自己的改名（保持种子状态），B 拿到锁后仍会被 RESTRICT 拒绝；
        # 要让 B 成功，A 须先把子行搬走
        a.execute("INSERT INTO departments VALUES (2, 'D2', NULL)")
        a.execute("UPDATE employees SET dept_id = 2 WHERE emp_id = 1")
        a.execute("COMMIT")
        t.join(10)
        self.assertEqual(result, {"deleted": True})
        self.assertEqual(
            [r["dept_id"] for r in eng.dump_table("departments")], [2]
        )

    def test_lock_timeout_raises(self):
        from relengine import Engine
        eng = Engine(lock_timeout=1)
        build_schema(eng)
        seed(eng)
        a = Connection(eng, "A")
        b = Connection(eng, "B")
        a.execute("BEGIN")
        a.execute("UPDATE departments SET dept_name = 'X' WHERE dept_id = 1")
        b.execute("BEGIN")
        with self.assertRaises(LockTimeoutError):
            b.execute("DELETE FROM departments WHERE dept_id = 1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
