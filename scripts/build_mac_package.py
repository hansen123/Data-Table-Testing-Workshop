"""构建 Mac 离线部署包（macOS / Intel x86_64 + Apple Silicon arm64 双架构）。

产出 dist/mac/dg-testbench-<ver>-macos-universal.zip + .sha256：
- 代码（app/web/scripts/tests）+ requirements + README + service.sh
  + deploy/ 的 Mac 安装/启动/双击入口/预检/手册
- wheels/      核心依赖，CPython 3.9–3.13 × macosx arm64/x86_64（含 universal2）
- wheels-db/   真库驱动（Oracle/MySQL/PG/Hive），按需 WITH_DB=1 安装
**不打包 data/（活库与密钥）**，首次启动自建空库。
与麒麟包（build_intranet_package.py）同构，仅平台标签与桌面入口不同。

用法：.venv/bin/python scripts/build_mac_package.py
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"
CPS = ("39", "310", "311", "312", "313")
# 必须按架构各下载一遍再合并：pip download 多 --platform 时每个包只挑一个"最优"
# 轮子（先给的 arm64 优先），x86_64 专属轮子会整批漏抓（实测 Intel 解析无解）。
ARCH_PLATFORMS = {
    "arm64": ["macosx_11_0_arm64", "macosx_11_0_universal2", "macosx_10_9_universal2"],
    "x86_64": ["macosx_11_0_x86_64", "macosx_11_0_universal2",
               "macosx_10_12_x86_64", "macosx_10_9_universal2"],
}
CODE_DIRS = ["app", "web", "scripts", "tests"]
DEPLOY_FILES = ["install-mac.sh", "launcher-mac.sh", "启动工坊.command",
                "preflight.py", "start.sh", "README-Mac.md"]
DB_DRIVERS = ["oracledb", "pymysql", "psycopg2-binary", "pyhive"]


def pip_download(dest: Path, args: list[str], cp: str, arch: str) -> None:
    # 默认 PyPI；构建机可用 DG_PIP_INDEX 换镜像（实测 PyPI IPv6 大 wheel 会停滞）
    index = os.environ.get("DG_PIP_INDEX", "https://pypi.org/simple")
    cmd = [str(PY), "-m", "pip", "download", "-d", str(dest),
           "--index-url", index, "--timeout", "30", "--retries", "3",
           "--only-binary=:all:", "--implementation", "cp",
           "--python-version", cp, "--abi", "cp" + cp]
    for p in ARCH_PLATFORMS[arch]:
        cmd += ["--platform", p]
    cmd += args
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"pip download 失败(cp{cp}/{arch}) exit={r.returncode}，见上方 pip 输出")


def copy_code(stage: Path) -> None:
    for d in CODE_DIRS:
        shutil.copytree(ROOT / d, stage / d,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for f in ["requirements.txt", "README.md", "service.sh"]:
        shutil.copy2(ROOT / f, stage / f)
    for name in DEPLOY_FILES:
        shutil.copy2(ROOT / "deploy" / name, stage / name)
    for f in stage.iterdir():
        if f.suffix in (".sh", ".command"):
            f.chmod(0o755)


def main() -> int:
    ver = "0.1.0"
    name = f"dg-testbench-{ver}-macos-universal"
    dist = ROOT / "dist" / "mac"
    stage = dist / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    copy_code(stage)
    (stage / "VERSION.txt").write_text(
        f"{name}\npython: cp39/cp310/cp311/cp312/cp313\n"
        f"platform: macosx >=11.0，arm64 与 x86_64 双架构（含 universal2）\n")

    wheels = stage / "wheels"
    wheels.mkdir()
    for cp in CPS:
        for arch in ARCH_PLATFORMS:
            print(f"== 核心依赖 cp{cp} {arch} ==")
            pip_download(wheels, ["-r", str(ROOT / "requirements.txt")], cp, arch)
            # sqlalchemy 的 greenlet 带 platform_machine 条件（x86_64/aarch64/…），
            # 本机构建机为 arm64 时评估为 false 会漏抓；两架构都无条件补抓
            pip_download(wheels, ["greenlet>=1"], cp, arch)
        # pip download 的需求 marker 按本机环境评估（--python-version 只管 wheel 标签）：
        # py<3.11 的 anyio 硬依赖 exceptiongroup 会被跳过；纯 Python 轮子抓一次即可
        if cp in ("39", "310"):
            pip_download(wheels, ["exceptiongroup>=1.0.2"], cp, "arm64")
    wdb = stage / "wheels-db"
    wdb.mkdir()
    for cp in CPS:
        for arch in ARCH_PLATFORMS:
            for drv in DB_DRIVERS:
                try:
                    pip_download(wdb, [drv], cp, arch)
                except RuntimeError as e:
                    print(f"[warn] {drv} cp{cp} {arch} 跳过: {e}")
    zip_path = shutil.make_archive(str(dist / name), "zip",
                                   root_dir=str(dist), base_dir=name)
    digest = hashlib.sha256(Path(zip_path).read_bytes()).hexdigest()
    (dist / f"{name}.zip.sha256").write_text(f"{digest}  {name}.zip\n")
    n_w = len(list(wheels.glob("*")))
    n_db = len(list(wdb.glob("*")))
    print(f"包: {zip_path}\nsha256: {digest}\nwheels={n_w} wheels-db={n_db} "
          f"size={Path(zip_path).stat().st_size / 1e6:.1f}MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())