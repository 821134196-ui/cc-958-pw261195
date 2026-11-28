"""演示用库结构：两张相互引用的表 + 一张挂 NOT DEFERRABLE 外键的审计表。

departments.head_emp_id ──┐ 互相引用（鸡生蛋问题，正是可延迟约束的用武之地）
employees.dept_id      ──┘
audit_log.entry_dept_id ──> departments（NOT DEFERRABLE，语句结束立即检查）
"""

from relengine.engine import Engine
from relengine.table import Column, ForeignKey, Table


def build_schema(engine: Engine):
    departments = Table(
        name="departments",
        columns=[
            Column("dept_id", nullable=False),
            Column("dept_name", nullable=False),
            Column("head_emp_id", nullable=True),   # 延迟期允许暂时悬空
        ],
        pk=("dept_id",),
        foreign_keys=[
            ForeignKey(
                name="fk_dept_head",
                columns=("head_emp_id",),
                ref_table="employees",
                ref_columns=("emp_id",),
                deferrable=True,
                initial_deferred=True,
            )
        ],
    )

    employees = Table(
        name="employees",
        columns=[
            Column("emp_id", nullable=False),
            Column("emp_name", nullable=False),
            Column("dept_id", nullable=False),
        ],
        pk=("emp_id",),
        foreign_keys=[
            ForeignKey(
                name="fk_emp_dept",
                columns=("dept_id",),
                ref_table="departments",
                ref_columns=("dept_id",),
                deferrable=True,
                initial_deferred=True,
            )
        ],
    )

    audit_log = Table(
        name="audit_log",
        columns=[
            Column("entry_id", nullable=False),
            Column("entry_dept_id", nullable=False),
        ],
        pk=("entry_id",),
        foreign_keys=[
            ForeignKey(
                name="fk_audit_dept",
                columns=("entry_dept_id",),
                ref_table="departments",
                ref_columns=("dept_id",),
                deferrable=False,          # NOT DEFERRABLE：语句结束立即拒绝
            )
        ],
    )

    engine.create_table(departments)
    engine.create_table(employees)
    engine.create_table(audit_log)


def seed(engine: Engine):
    """初始已提交状态：部门 D1 + 员工 E1，互相引用闭合。"""
    engine.seed("departments", {
        "dept_id": 1, "dept_name": "D1", "head_emp_id": 1,
    })
    engine.seed("employees", {
        "emp_id": 1, "emp_name": "E1", "dept_id": 1,
    })
