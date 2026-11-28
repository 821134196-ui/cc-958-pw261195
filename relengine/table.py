"""表结构定义：列、外键、表。

表本身只是元数据；行存放在 RowStore，索引项存放在各 Index 里。
"""

from dataclasses import dataclass, field


@dataclass
class Column:
    name: str
    nullable: bool = True


@dataclass
class ForeignKey:
    """从本表列指向父表列的外键。

    deferrable=True 且 initial_deferred=True：
        默认 DEFERRABLE INITIALLY DEFERRED，语句结束不检查，提交点检查；
        会话内可用 SET CONSTRAINTS ... IMMEDIATE 切到语句结束检查。
    deferrable=False：
        等价 NOT DEFERRABLE，始终在语句结束立即检查。
    on_delete='RESTRICT'：删除/修改父行时，若仍有子行引用则拒绝
    （父行锁的获取也发生在这里，用于制造真实的跨连接阻塞）。
    """

    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]
    name: str
    deferrable: bool = True
    initial_deferred: bool = True
    on_delete: str = "RESTRICT"

    @property
    def initially_deferred(self) -> bool:
        return self.deferrable and self.initial_deferred


@dataclass
class Table:
    name: str
    columns: list[Column]
    pk: tuple[str, ...]
    unique_keys: list[tuple[str, ...]] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)

    def column(self, name: str) -> Column:
        for c in self.columns:
            if c.name == name:
                return c
        raise KeyError(f"表 {self.name} 没有列 {name}")

    def has_column(self, name: str) -> bool:
        return any(c.name == name for c in self.columns)
