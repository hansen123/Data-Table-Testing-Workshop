"""执行策略：把"能不能写、能不能建表、要不要回滚"从调用方自觉变成显式契约。

此前的形态是执行器函数上带一串默认参数（rollback=True、allow_drop_table=True），
service 调用时不传，等于默认放开；而只读校验写在 service 里，任何直接调用
executor.run_scripts 的路径（脚本、后续新增的 API）都天然绕过。

现在由 service 构造一个不可变的 ExecutionPolicy，执行器只认它：
- readonly：只允许 SELECT/WITH，其余四段脚本一律拒绝；
- allow_dml：是否允许 INSERT/UPDATE/DELETE/MERGE；
- allow_ddl：是否允许 CREATE/ALTER/DROP/TRUNCATE（默认关闭）；
- allow_drop_table：在 allow_ddl 基础上再放开 DROP TABLE；
- assert_only：只执行断言段（对生产快照做纯只读核对时用）；
- rollback / statement_timeout / max_statements：执行参数。

策略与执行分离后，"安全默认"是构造出来的，而不是靠每个调用点记得传参数。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExecutionPolicy:
    rollback: bool = True
    run_setup: bool = True
    # 安全默认：只读 + 禁止 DML。service 会显式构造策略；直接调用 run_scripts
    # 而没传策略的路径（脚本/新入口）不能再默认拿到"允许 DML"的能力，需要写能力必须显式传。
    readonly: bool = True
    allow_dml: bool = False
    allow_ddl: bool = False
    allow_drop_table: bool = False
    assert_only: bool = False
    statement_timeout: int = 60
    max_statements: int = 200

    @property
    def executed_fields(self) -> tuple[str, ...]:
        """本次实际会执行的脚本段（用于安全预检与语句数统计）。"""
        if self.assert_only:
            return ("assert_sql",)
        return ("setup_sql", "act_sql", "assert_sql", "teardown_sql")

    def describe(self) -> str:
        mode = "只读" if self.readonly else "造数"
        extra = "，仅执行断言" if self.assert_only else ""
        return (f"{mode}模式{extra}；DML={'允许' if self.allow_dml else '禁止'}，"
                f"DDL={'允许' if self.allow_ddl else '禁止'}，"
                f"回滚={'是' if self.rollback else '否'}")
