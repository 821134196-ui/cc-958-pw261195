"""引擎异常体系。

错误按发生时机分成三层，正好对应题目要求的三种结局：
- StatementError：语句结束检查（立即约束 / 唯一性 / 父行 RESTRICT）拒绝，
  事务仍然存活，只回滚这一条语句。
- CommitError：提交点对整个修改后状态做全量校验失败，事务整体回滚。
- LockTimeoutError：行级锁等待超时（演示里用回调把“正在等待”暴露出来）。
"""


class EngineError(Exception):
    """所有引擎错误的基类。"""


class StatementError(EngineError):
    """语句被拒绝；事务不中止，语句产生的索引项/行改动被撤回。"""


class CommitError(EngineError):
    """提交点延迟约束校验失败；事务已被整体回滚。"""


class LockTimeoutError(EngineError):
    """等待其他事务持有的行锁超时。"""
