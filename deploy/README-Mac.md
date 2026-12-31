# Mac 离线安装与启动（Intel x86_64 / Apple Silicon arm64 通用包）

包：`dg-testbench-0.1.0-macos-universal.zip`（随附 `.sha256`）。
与麒麟内网包同构：代码 + 随包 wheels，**全程可不联网**；**不含 data/（活库与密钥）**，首次启动自建空库。

## 0. 前提

- macOS 11+（Intel 与 Apple Silicon 同下限：随包 greenlet/universal2 二进制 wheel 标签为 macosx_11_0）。
- 已有 `python3 >= 3.9`：CLT 自带 3.9.6、python.org 安装包、brew 均可。
  检查：`python3 -V`。没有则先装 python.org 的 macOS 安装包（或 `brew install python@3.12`）。
- 校验包完整性（可选但建议）：`shasum -a 256 -c dg-testbench-0.1.0-macos-universal.zip.sha256`。

## 1. 安装

双击 zip 解压（或 `unzip`），进入解压目录：

```bash
bash install-mac.sh             # 核心依赖，全离线（--no-index --find-links wheels）
WITH_DB=1 bash install-mac.sh   # 额外装 Oracle/MySQL/PG 真库驱动（wheels-db/）
PYTHON=python3.12 bash install-mac.sh   # 指定解释器
```

install-mac.sh 会：建 `.venv` → 离线装依赖 → 跑 `preflight.py` 只读预检 →
对本包目录 `xattr -dr com.apple.quarantine` 解隔离（zip 属下载件，不清除双击 `.command` 会被 Gatekeeper 拦）→ 补执行位。
预检只读：不写库、不连真库；有 FAIL 会明确列出缺哪个依赖。

## 2. 启动

- 双击包根「**启动工坊.command**」：服务没起就后台拉起，起来后自动开浏览器。
- 或命令行：`bash start.sh`（前台，Ctrl-C 停）。
- 默认 `http://127.0.0.1:8010`（避开开发机常见的 8770）；改端口：`PORT=8020 bash start.sh`，
  双击入口同样读 `PORT`（可在 Terminal 里 `PORT=8020 bash launcher-mac.sh`）。
- 安全默认值与内网包一致：`DG_FORCE_ROLLBACK=true`（执行完强制回滚）、`DG_LLM_MODE=mock`（离线引擎）、
  `DG_ALLOWED_HOSTS=localhost,127.0.0.1`。连真库只读核验前按需改白名单，见 README 与部署手册。
- 无头/自测：`DG_NO_OPEN=1 bash launcher-mac.sh` 只起服务不开浏览器。

## 3. 开机自启（可选）

```bash
bash service.sh install     # 写 ~/Library/LaunchAgents/cn.local.dg-testbench.plist
bash service.sh status      # 查看
bash service.sh uninstall   # 移除
```

service.sh 默认端口 8770，与双击入口的 8010 不同；如需一致用 `DG_PORT=8010 bash service.sh install`。
同一台机器只建议保留一种常驻方式，避免两个实例争端口。

## 4. 目录与边界

- `wheels/`：核心依赖 cp39–cp313 × arm64/x86_64（含 universal2），安装时 pip 按本机标签自动选。
- `wheels-db/`：oracledb / pymysql / psycopg2-binary / pyhive，仅 `WITH_DB=1` 安装。
- 不随包：`data/`（活库、上传件、`.llm_key` 密钥）、`.venv`、logs、reports、deliverables。
  模型 Key 与真库连接在界面里另行配置；密钥加密落库依赖 cryptography（已随包）。
- 卸载：删除解压目录即可；若装过开机自启先 `bash service.sh uninstall`。