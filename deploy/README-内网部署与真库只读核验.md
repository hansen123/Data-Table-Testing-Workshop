# 内网部署与真库只读核验手册（银河麒麟 V10 SP1 2203 / x86_64）

适用目标：银河麒麟桌面操作系统 V10 SP1（2203）、内核 5.4.18-53-generic、AMD EPYC（x86_64）、
glibc ≥ 2.28、UKUI。包内 wheels 覆盖 CPython 3.8 / 3.9 / 3.10（manylinux x86_64 + 纯 Python）。
**本包不含任何活库数据与密钥**（data/ 不随包）；首次启动自建空库。

## 0. 前提核对
```bash
python3 -V          # 需 >= 3.8；麒麟若自带 3.7 请改用 python3.8/3.9/3.10 或 PYTHON=... 指定
ldd --version | head -1   # glibc >= 2.28（manylinux_2_28 wheel 需要）
uname -m            # x86_64
```
系统「未激活」不影响 Python 与本工具运行。

## 1. 离线安装
```bash
tar xzf dg-testbench-*.tar.gz && cd dg-testbench-*/
bash install.sh                 # 核心依赖，全部来自 wheels/，不联网
WITH_DB=1 bash install.sh       # 需连 Oracle/MySQL/PG 真库时加装驱动
```
达梦 DM8 的 dmPython 不在 PyPI，随达梦客户端提供：先配 `DM_HOME` 再单独装。
Hive/Spark 需 `pyhive`（wheels-db 已含）+ `thrift`；thrift 在 PyPI 仅 sdist 无 wheel，
不随包，需内网源另行提供（离线编译或预装）。SASL 认证另需 `thrift_sasl`+`sasl`（同为 C 扩展/无 manylinux wheel）。

## 2. 启动
```bash
bash start.sh                   # 默认 127.0.0.1:8010，离线 mock 引擎
# 连真库前设置主机白名单（硬约束，非白名单主机拒绝连接）：
DG_ALLOWED_HOSTS="10.x.x.x,localhost,127.0.0.1" bash start.sh
```
浏览器开 `http://127.0.0.1:8010`。内网模型地址确认后在「模型库」配置 base_url/Key，
Key 以 Fernet 加密落库（密钥环 `data/.secret_keys`，0600，与库分离）。

## 3. 真库只读核验（核心安全约束）
默认即只读安全态，核验前逐项确认：
1. `force_rollback=true`（start.sh 默认）：连库执行在事务内跑完**强制回滚**，真库不留痕。
2. 项目 `readonly_mode` 默认开启：生成脚本只含 SELECT；造数/清理语句被丢弃。
3. `allow_ddl=false`、`allow_drop_table=false`：建表/删表静态拦截。
4. 只读闸门 + 无 WHERE 的 DELETE/UPDATE + 权限变更语句静态拦截（sqlguard）。
5. `DG_ALLOWED_HOSTS` 白名单：只允许点名主机。

核验路径（二选一）：
- **连库执行**：执行页填 DSN → 发起 → 事务内跑 SELECT 断言 → 自动回滚 → 出报告。
  报告含缺陷统计/饼图/案例总览，可按案例编号回溯到测试 SQL。
- **查数验证 / 离线回填**：外网导出交付包 → 内网按说明执行 → 回传
  `03_result_template.csv` → 工具按容差自动判定出报告（不依赖人工填结论）。

判定口径：违规条数应为 0、差额应为 0；容差默认相对误差，可在项目级改。
**核验只读证明**：执行前后对目标表做 `SELECT COUNT(*)`/checksum 对比应一致（回滚生效）；
报告「已回滚全部变更（默认不落库）」字样为回滚凭证。

## 4. 预检与回归
```bash
.venv/bin/python preflight.py          # 解释器/依赖/加密/只读默认值/端口
.venv/bin/python -m unittest discover -s tests -q   # 199 项离线回归
```

## 5. 密钥轮换（可选，运维触发）
```bash
.venv/bin/python scripts/rotate_secrets.py --dry-run   # 只读看分布
.venv/bin/python scripts/rotate_secrets.py             # 开双钥窗口+重加密
# 观察 >=7 天、确认无仅旧钥可解后：
.venv/bin/python scripts/rotate_secrets.py --retire    # 退役旧钥
```

## 6. 边界与已知局限
- 单机工具：密钥环与库同机，能同时拿到两者者仍可解；不假装 KMS。
- 缺 cryptography 时拒绝保存密钥（400+安装指引），不明文降级。
- 内网模型未接入前 `DG_LLM_MODE=mock`，产出为离线引擎结果，**不代表真实模型质量**。
- 方言兼容持续项：跟踪新生成用例 ERROR 率，按方言补规则卡。

## 7. 双击快捷方式（麒麟/UKUI 桌面）
```bash
bash install-desktop.sh     # 在 ~/桌面 生成「数据表处理测试工坊.desktop」并标记信任
```
之后双击桌面图标：`launcher.sh` 检测服务没起就后台拉起（日志 logs/launcher.log），
就绪后 `xdg-open http://127.0.0.1:8010`。服务已在跑则直接开浏览器，不重复起进程。
首次双击若 UKUI 仍拦「未信任」，右键允许运行一次即可。