"""ORM 模型。

数据组织方式刻意做成「一次需求分析 = 一个 Project」的树形结构：
Project → FunctionPoint → TestCase → SqlScript，加一份 Run 记录执行结果。
理由：数据治理测试是按需求批次推进的，用例要能整体导出成一份交付文档；
如果做成平铺的"用例库"，导出时要靠标签反查，反而难用。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import List, Optional

from sqlalchemy import (
    JSON, DateTime, Float, ForeignKey, Integer, String, Text, Boolean,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class ModelProfile(Base):
    """一个可复用的模型配置。

    为什么独立成表：模型是可复用的基础设施，不该跟项目绑死。
    原来配置存在 Project 上，每新建一个分析就要重填地址和 Key ——
    明明用的是同一个模型。现在配一次，各项目挑一个即可。

    Project 上保留 llm_* 字段做兼容：老项目没有 profile 时仍能按原方式工作，
    环境变量里的全局配置也继续作为最后的兜底。
    """
    __tablename__ = "model_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))            # 显示名："DeepSeek 公网"
    mode: Mapped[str] = mapped_column(String(20), default="openai_compat")  # openai_compat / mock
    base_url: Mapped[str] = mapped_column(String(300), default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    # 密文（config.SecretBox），永不回显
    api_key_enc: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(Text, default="")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class PlatformConn(Base):
    """任务来源库（任务来源平台）的全局连接：连接1 只配一次，所有项目共用。

    平台是"一个"内网系统，按项目各配一遍既冗余又容易配错；拉取建项目也不再
    复制连接。单行表（id 恒为 1），密码密文单独存，永不回显。
    项目上的 query_conn 列保留作历史留痕，新流程不再读写它。
    """
    __tablename__ = "platform_conn"

    id: Mapped[int] = mapped_column(primary_key=True)
    conn: Mapped[dict] = mapped_column(JSON, default=dict)
    password_enc: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    dialect: Mapped[str] = mapped_column(String(20), default="ansi")
    req_text: Mapped[str] = mapped_column(Text, default="")
    ddl_text: Mapped[str] = mapped_column(Text, default="")
    # 解析结果缓存：{"tables": [...], "summary": "..."}
    ddl_parsed: Mapped[dict] = mapped_column(JSON, default=dict)
    # 用户补充的约束/口径说明（比需求更硬，生成 SQL 时优先遵守）
    rule_notes: Mapped[str] = mapped_column(Text, default="")
    # 项目级默认容差：生成用例时按断言类型折算后写入 TestCase，
    # 用例上保留具体值，查询/展示/报告都不用再回溯项目配置
    default_tol_type: Mapped[str] = mapped_column(String(10), default="rel")
    default_tol_value: Mapped[float] = mapped_column(Float, default=0.001)
    llm_mode: Mapped[str] = mapped_column(String(20), default="mock")
    # 指向全局模型库里的一个配置。为空时回退到下面的项目内字段（老数据兼容）
    model_profile_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("model_profiles.id", ondelete="SET NULL"), nullable=True
    )
    # 只读核查模式：生成的脚本只有 SELECT，不含任何增删改。
    # 口径文档改完做回归验证时，跑的是已有数据的查询核对，
    # 造数既慢又危险（连错库就是事故），所以默认开启。
    readonly_mode: Mapped[bool] = mapped_column(Boolean, default=True)
    # 演练项目：DDL 是编造的假表，只用于验证链路。其值域/关联不得沉淀进
    # 全局字典，否则会以"最新来源"身份顶掉真实项目的口径（2026-11-30 事故）。
    is_rehearsal: Mapped[bool] = mapped_column(Boolean, default=False)
    # 项目级模型配置：不同项目可能连不同模型（一个走内网大模型、一个走离线规则），
    # 空值表示回退到环境变量里的全局配置
    llm_base_url: Mapped[str] = mapped_column(String(300), default="")
    llm_model: Mapped[str] = mapped_column(String(120), default="")
    # 存的是密文（见 config.SecretBox），不是明文
    llm_api_key_enc: Mapped[str] = mapped_column(Text, default="")
    # 数据库连接（结构化存，密码单独加密）。空 = 用内置演示库或临时输入的 DSN
    db_conn: Mapped[dict] = mapped_column(JSON, default=dict)
    db_password_enc: Mapped[str] = mapped_column(Text, default="")
    # 历史查数连接槽位：平台连接全局化（platform_conn 表）后新流程不再读写，
    # 保留仅为老项目数据留痕。连接1 现在全局配一次，见 PlatformConn。
    query_conn: Mapped[dict] = mapped_column(JSON, default=dict)
    query_password_enc: Mapped[str] = mapped_column(Text, default="")
    # 来源追溯：从平台拉取的任务编号与对应研发人员，报告与项目页据此追责到人。
    source_task_id: Mapped[str] = mapped_column(String(64), default="")
    developer: Mapped[str] = mapped_column(String(64), default="")
    # 平台测试状态快照。手工项目与拉取时未带
    # 状态的老数据为空串；列表筛选据此区分「手工 / 未记录 / 具体状态」。
    source_status: Mapped[str] = mapped_column(String(32), default="")
    # 拉取来源快照的时间与内容指纹，报告可说明本项目依据的平台文档版本。
    source_pulled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    source_req_sha256: Mapped[str] = mapped_column(String(64), default="")
    source_caliber_sha256: Mapped[str] = mapped_column(String(64), default="")
    source_ddl_sha256: Mapped[str] = mapped_column(String(64), default="")
    # 最近一次生成的提示（规则命中、去重保留、表不在 DDL 等）。
    # 后台任务没有同步响应可带 warnings，落库后前端刷新项目时回显。
    gen_warnings: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft/points/cases/sql/done/needs_review
    # 软删除：删项目不物理删除，执行记录与验收留痕要能追溯。
    # 列表与 CLI 默认过滤 deleted_at 不为空的项目。
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )

    # 选中的模型配置（可为空，空则回退到项目内字段）
    model_profile: Mapped[Optional["ModelProfile"]] = relationship(lazy="selectin")

    points: Mapped[List["FunctionPoint"]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="FunctionPoint.seq"
    )


class FunctionPoint(Base):
    """功能点 = 数据变换单元（DTU）。

    与 UI 功能测试的区别：这里的"功能"是「把 A 表按某规则变形成 B 表」，
    而不是「点某个按钮」。字段因此围绕输入/变换/输出/断言设计。
    """
    __tablename__ = "function_points"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(200))
    module: Mapped[str] = mapped_column(String(200), default="")
    # 变换类型：clean/dedup/join/aggregate/filter/derive/scd/quality/load
    dtu_type: Mapped[str] = mapped_column(String(30), default="derive")
    source_tables: Mapped[list] = mapped_column(JSON, default=list)
    target_table: Mapped[str] = mapped_column(String(200), default="")
    logic_summary: Mapped[str] = mapped_column(Text, default="")
    # 断言维度提示，如 ["count","unique","reconcile"]
    assertion_hints: Mapped[list] = mapped_column(JSON, default=list)
    priority: Mapped[str] = mapped_column(String(4), default="P1")
    source_quote: Mapped[str] = mapped_column(Text, default="")
    editable: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now)

    project: Mapped["Project"] = relationship(back_populates="points")
    cases: Mapped[List["TestCase"]] = relationship(
        back_populates="point", cascade="all, delete-orphan", order_by="TestCase.seq"
    )


class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    point_id: Mapped[int] = mapped_column(ForeignKey("function_points.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer, default=0)
    case_code: Mapped[str] = mapped_column(String(40), default="")   # TC-001
    title: Mapped[str] = mapped_column(String(300))
    # 维度：normal/boundary/exception/dirty/reconcile/idempotent/timeliness
    dimension: Mapped[str] = mapped_column(String(20), default="normal")
    # 断言类型决定 SQL 骨架：count/unique/not_null/reconcile/domain/compare/idempotent
    assertion_kind: Mapped[str] = mapped_column(String(20), default="count")
    precondition: Mapped[str] = mapped_column(Text, default="")
    test_data_desc: Mapped[str] = mapped_column(Text, default="")
    expected_desc: Mapped[str] = mapped_column(Text, default="")
    expected_value: Mapped[str] = mapped_column(String(200), default="")
    # 期望值的来源，让"这个数是怎么来的"变成可核查的事实而不是猜测：
    #   derived_from_data 由造数推算 / from_requirement 需求原文明确
    #   from_rules 业务约束明确 / model_inferred 模型推断（需人工确认）
    value_basis: Mapped[str] = mapped_column(String(24), default="")
    # 容差：exact 必须精确相等；abs 允许绝对误差；rel 允许相对误差（按期望值比例）
    # 条数类断言一律 exact —— 差一条就是数据丢失，放宽容差等于放过缺陷
    tolerance_type: Mapped[str] = mapped_column(String(10), default="exact")
    tolerance_value: Mapped[float] = mapped_column(Float, default=0.0)
    priority: Mapped[str] = mapped_column(String(4), default="P1")
    # 覆盖槽位 key（slots.py / case_rules.py 计算）。rule.* 表示来自内置规则库，
    # gen_sql 据此回查规则的 SQL 模板作参考
    slot: Mapped[str] = mapped_column(String(60), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now)

    point: Mapped["FunctionPoint"] = relationship(back_populates="cases")
    script: Mapped[Optional["SqlScript"]] = relationship(
        back_populates="case", cascade="all, delete-orphan", uselist=False
    )


class SqlScript(Base):
    __tablename__ = "sql_scripts"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    case_id: Mapped[int] = mapped_column(ForeignKey("test_cases.id", ondelete="CASCADE"))
    dialect: Mapped[str] = mapped_column(String(20), default="ansi")
    setup_sql: Mapped[str] = mapped_column(Text, default="")   # 造数
    act_sql: Mapped[str] = mapped_column(Text, default="")     # 触发加工（可空）
    assert_sql: Mapped[str] = mapped_column(Text, default="")  # 断言，必须回 actual/expected/verdict
    expected_value: Mapped[str] = mapped_column(String(200), default="")
    teardown_sql: Mapped[str] = mapped_column(Text, default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # 断言关键取值的依据（主键/码值范围/阈值出自哪条规则、字典表或需求）；
    # rule.* 槽位带 rule#id 回指规则行，审计按它回查
    basis: Mapped[str] = mapped_column(Text, default="")
    # 方言体检结果，是 list[str]
    lint_warnings: Mapped[list] = mapped_column(JSON, default=list)
    validated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    case: Mapped["TestCase"] = relationship(back_populates="script")


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    dialect: Mapped[str] = mapped_column(String(20), default="")
    # 本次执行连的是内置演示库（SQLite）。报告必须显著标注，
    # 否则演示数据上的"全部通过"会被当成真实库的验收结论
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    dsn_masked: Mapped[str] = mapped_column(String(300), default="")   # 脱敏后的连接标识
    status: Mapped[str] = mapped_column(String(20), default="running")  # running/done/error
    rolled_back: Mapped[bool] = mapped_column(Boolean, default=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    errored: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    log: Mapped[str] = mapped_column(Text, default="")
    # 报告文件路径（HTML / Excel），自动化跑批时生成，前端可直接下载
    report_html: Mapped[str] = mapped_column(String(400), default="")
    report_xlsx: Mapped[str] = mapped_column(String(400), default="")
    # 报告文件格式版本：列语义修过（测试点=检查项）后，旧快照文件在下载时按新版重生成
    report_format: Mapped[int] = mapped_column(Integer, default=0)
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual / cli / schedule
    # 本次执行时项目的可追溯性指标：结论的可信度不该靠感觉，要写进报告
    evidence_ratio: Mapped[float] = mapped_column(Float, default=1.0)
    untraced_notes: Mapped[str] = mapped_column(Text, default="")
    # 执行时的脚本快照：用例重新生成后，历史执行仍能回答"当时跑的是哪条 SQL"。
    # 每条含 case_id / case_code / assert_sql / expected_value / 容差。
    script_snapshot: Mapped[list] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    results: Mapped[List["CaseResult"]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )


class CaseResult(Base):
    __tablename__ = "case_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    case_id: Mapped[int] = mapped_column(Integer, default=0)
    case_code: Mapped[str] = mapped_column(String(40), default="")
    title: Mapped[str] = mapped_column(String(300), default="")
    verdict: Mapped[str] = mapped_column(String(10), default="skip")  # pass/fail/error/skip
    actual: Mapped[str] = mapped_column(String(300), default="")
    expected: Mapped[str] = mapped_column(String(300), default="")
    # 差额与容差一并落库：报告要让人一眼看出"差了多少、超了多少"
    diff: Mapped[str] = mapped_column(String(300), default="")
    tolerance_desc: Mapped[str] = mapped_column(String(120), default="")
    assertion_kind: Mapped[str] = mapped_column(String(20), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0)

    run: Mapped["Run"] = relationship(back_populates="results")


class Task(Base):
    """长任务记录：生成/执行各一条，同步与异步入口共用。

    任务表解决的是"可追溯 + 重启可见"：
    进程在长任务中崩溃后，启动时把 running/queued 标成 interrupted，
    用户/运维能查到这次跑过，而不是什么都没有。
    异步入口（generate/async、execute/async）还用它做排队与进度观测。
    """
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(20), default="")   # points/cases/sql/pipeline/execute
    status: Mapped[str] = mapped_column(String(20), default="running")  # running/done/failed/interrupted
    progress: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class GenerationLock(Base):
    """跨进程的生成锁。

    进程内 threading.Lock 在 uvicorn --workers>1 / 多实例部署时失效；
    用一张表 + 主键冲突做互斥，任何进程都能看到"这个项目正在生成"。
    进程崩溃留下的锁由 acquired_at + TTL 清理。
    """
    __tablename__ = "generation_locks"

    project_id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), primary_key=True, default="generate")
    owner: Mapped[str] = mapped_column(String(64), default="")
    acquired_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class DictEntry(Base):
    """跨项目的数据字典沉淀（码值 / 外键关联）。

    为什么独立成全局表而不挂在 Project 下：字典是共享基础设施，
    A 项目 DDL 注释里的 [值域]/[关联] 应该能帮到 B 项目。挂在项目下会随项目删除而消失。
    source_project_id 只作来源留痕，**不设外键级联**——删项目不删知识。
    同一 (kind, table, column) 以最新来源覆盖，updated_at 记录生效时间。
    """
    __tablename__ = "dict_entries"
    __table_args__ = (
        UniqueConstraint("kind", "table_name", "column_name", name="uq_dict_kind_table_col"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))                 # domain / fk
    table_name: Mapped[str] = mapped_column(String(200))          # 大写表名（不含 schema）
    column_name: Mapped[str] = mapped_column(String(200))         # 大写列名
    # domain: {"raw","values","lo","hi"}；fk: {"target":"ODS_CUST.CUST_NO"}
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    source_project_id: Mapped[int] = mapped_column(Integer, default=0)
    source_label: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class CaseRule(Base):
    """内置测试用例点规则库（全局，不挂项目）。

    来源：《测试点规则与案例对齐汇总.xlsx》对齐汇总表 67 行（模型层/集市层/
    指标层/接口层/标准层/新老比对），原文逐条入库，来源可追溯；另附 1 条标准层
    「字段截断检查」补充规则（source 单独标注为内置补充）。
    生成功能点用例时按目标表层级前缀（FDM_/ADM_/IDM_/SIL_/SDM_）自动匹配启用规则，
    规则组转成覆盖槽位 + 提示词参考；SQL 模板在 gen_sql 时作骨架参考。
    规则可导入、可编辑、可停用；builtin 标记内置种子，来源可追溯。
    """
    __tablename__ = "case_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    layer: Mapped[str] = mapped_column(String(20), default="fdm")  # fdm/adm/idm/sil/sdm/migration
    checkpoint: Mapped[str] = mapped_column(String(120), default="")  # 对齐后的规则测试点名（如 字段空值率/金额校验）
    name: Mapped[str] = mapped_column(String(200), default="")     # 样例表名/指标名/案例名
    field_cn: Mapped[str] = mapped_column(String(200), default="")
    field_en: Mapped[str] = mapped_column(String(200), default="")
    intent: Mapped[str] = mapped_column(String(120), default="")   # 测试意图（主键唯一/空值率检查…）
    description: Mapped[str] = mapped_column(Text, default="")     # 测试描述
    expected: Mapped[str] = mapped_column(Text, default="")        # 预期结果
    sql_template: Mapped[str] = mapped_column(Text, default="")    # 测试 SQL（可含 ${etl_date} 占位）
    rule_desc: Mapped[str] = mapped_column(Text, default="")       # 规则描述（规则库原文，仅规则无案例行也有）
    prompt: Mapped[str] = mapped_column(Text, default="")          # 提示词（规则库原文，标准层为空）
    # 匹配后归属的槽位组（case_rules.py 计算）；空 = 仅作提示词指导，不产槽位
    group_key: Mapped[str] = mapped_column(String(60), default="")
    dimension: Mapped[str] = mapped_column(String(20), default="")
    assertion_kind: Mapped[str] = mapped_column(String(20), default="")
    priority: Mapped[str] = mapped_column(String(4), default="P1")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(200), default="")   # 来源文件名/说明
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class StdDictField(Base):
    """全局标准数据字典（字段定义，由《数据标准-数据字典报送》Excel 导入）。

    以英文名（eng_name = STD_ENG_NAME_ABBR 大写）为主键索引，用于关联 SDM 目标表字段，
    提供中文字段名、业务/逻辑数据类型、长度精度及关联代码分类名称（code_category）。
    """
    __tablename__ = "std_dict_fields"

    id: Mapped[int] = mapped_column(primary_key=True)
    eng_name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    eng_short: Mapped[str] = mapped_column(String(200), index=True, default="")
    cn_name: Mapped[str] = mapped_column(String(300), default="")
    code_category: Mapped[str] = mapped_column(String(200), index=True, default="")
    std_type: Mapped[str] = mapped_column(String(60), default="")
    std_format: Mapped[str] = mapped_column(String(60), default="")
    length: Mapped[str] = mapped_column(String(40), default="")
    precision: Mapped[str] = mapped_column(String(40), default="")
    source: Mapped[str] = mapped_column(String(200), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


class StdCodeItem(Base):
    """全局标准代码表（由《数据标准-数据字典报送》Excel「代码表」sheet 导入）。

    通过 category（CODE_CATEGORY_NAME）与 StdDictField.code_category 关联，
    保存标准码值取值（code_value）、中文语义（code_name）与定义说明（code_definition）。
    """
    __tablename__ = "std_code_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(200), index=True)
    code_value: Mapped[str] = mapped_column(String(120), default="")
    code_name: Mapped[str] = mapped_column(String(300), default="")
    code_definition: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(200), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now
    )


def to_dict(obj) -> dict:
    """轻量序列化：只输出可 JSON 化的列，避开 ORM 内部状态。"""
    out = {}
    for col in obj.__table__.columns:
        v = getattr(obj, col.name)
        if isinstance(v, datetime):
            v = v.strftime("%Y-%m-%d %H:%M:%S")
        out[col.name] = v
    return out
