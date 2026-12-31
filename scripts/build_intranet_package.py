"""构建内网离线部署包（银河麒麟 V10 SP1 / x86_64）。

产出 dist/intranet/dg-testbench-<ver>-kylin-x86_64.tar.gz + .sha256：
- 代码（app/web/scripts/tests）+ requirements + README + deploy/ 安装启动预检手册
- wheels/      核心依赖，CPython 3.8/3.9/3.10 manylinux x86_64 + 纯 Python
- wheels-db/   真库驱动（Oracle/MySQL/PG/Hive），按需 WITH_DB=1 安装
**不打包 data/（活库与密钥）**，首次启动自建空库。

用法：.venv/bin/python scripts/build_intranet_package.py
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = ROOT / ".venv" / "bin" / "python"
CPS = ("38", "39", "310")
PLATFORMS = ["manylinux2014_x86_64", "manylinux_2_17_x86_64",
             "manylinux_2_28_x86_64", "manylinux_2_34_x86_64"]
CODE_DIRS = ["app", "web", "scripts", "tests"]
DB_DRIVERS = ["oracledb", "pymysql", "psycopg2-binary", "pyhive"]


def pip_download(dest: Path, args: list[str], cp: str) -> None:
    # 默认 PyPI；国内/内网构建机可用 DG_PIP_INDEX 换镜像（实测 PyPI IPv6 大 wheel 会停滞）
    index = os.environ.get("DG_PIP_INDEX", "https://pypi.org/simple")
    cmd = [str(PY), "-m", "pip", "download", "-d", str(dest),
           "--index-url", index, "--timeout", "30", "--retries", "3",
           "--only-binary=:all:", "--implementation", "cp",
           "--python-version", cp, "--abi", "cp" + cp]
    for p in PLATFORMS:
        cmd += ["--platform", p]
    cmd += args
    r = subprocess.run(cmd)
    if r.returncode != 0:
        raise RuntimeError(f"pip download 失败(cp{cp}) exit={r.returncode}，见上方 pip 输出")


def copy_code(stage: Path) -> None:
    for d in CODE_DIRS:
        shutil.copytree(ROOT / d, stage / d,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for f in ["requirements.txt", "README.md"]:
        shutil.copy2(ROOT / f, stage / f)
    for f in (ROOT / "deploy").iterdir():
        if f.is_file():
            shutil.copy2(f, stage / f.name)


def main() -> int:
    ver = "0.1.0"
    name = f"dg-testbench-{ver}-kylin-x86_64"
    dist = ROOT / "dist" / "intranet"
    stage = dist / name
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    copy_code(stage)
    (stage / "VERSION.txt").write_text(
        f"{name}\npython: cp38/cp39/cp310\nplatform: manylinux x86_64 (glibc>=2.17/2.28)\n")

    wheels = stage / "wheels"
    wheels.mkdir()
    for cp in CPS:
        print(f"== 核心依赖 cp{cp} ==")
        pip_download(wheels, ["-r", str(ROOT / "requirements.txt")], cp)
        # pip download 的需求 marker 按本机环境评估（--python-version 只管 wheel 标签），
        # 条件依赖会被跳过；py<3.11 的 anyio 硬依赖这里无条件补抓
        pip_download(wheels, ["exceptiongroup>=1.0.2"], cp)
        # sqlalchemy 的 greenlet 带 platform_machine 条件（x86_64/aarch64/…），
        # mac arm64 自证评估为 false 会漏抓；目标麒麟 x86_64 必需，无条件补抓
        pip_download(wheels, ["greenlet>=1"], cp)
    # 麒麟/Debian 系 python3 缺 ensurepip，离线建 venv 需随包 pip wheel 以 zip 引导
    print("== pip 引导 wheel ==")
    pip_download(wheels, ["pip", "setuptools", "wheel"], CPS[0])
    wdb = stage / "wheels-db"
    wdb.mkdir()
    for cp in CPS:
        for drv in DB_DRIVERS:
            try:
                pip_download(wdb, [drv], cp)
            except RuntimeError as e:
                print(f"[warn] {drv} cp{cp} 跳过: {e}")
    tar = dist / f"{name}.tar.gz"
    with tarfile.open(tar, "w:gz") as tf:
        tf.add(stage, arcname=name)
    digest = hashlib.sha256(tar.read_bytes()).hexdigest()
    (dist / f"{name}.tar.gz.sha256").write_text(f"{digest}  {name}.tar.gz\n")
    n_w = len(list(wheels.glob("*")))
    n_db = len(list(wdb.glob("*")))
    print(f"包: {tar}\nsha256: {digest}\nwheels={n_w} wheels-db={n_db} "
          f"size={tar.stat().st_size / 1e6:.1f}MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())