"""会话门面：让调用方写 conn.execute(sql) 而不是 engine.execute(sess, sql)。"""

from .engine import Engine, Result, Session

__all__ = ["Connection", "Engine", "Result", "Session"]


class Connection:
    def __init__(self, engine: Engine, name: str):
        self.engine = engine
        self.sess = engine.new_session(name)
        self.name = name

    @property
    def xid(self) -> int:
        return self.sess.xid

    def execute(self, sql: str) -> Result:
        return self.engine.execute(self.sess, sql)
