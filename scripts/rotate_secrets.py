"""密钥轮换：① 双钥窗口 → ② 重加密旧密文 → ③ 退役旧钥。

默认（不带参数）= ①+②：生成新主钥插入密钥环首位（旧钥留作回退，双钥窗口内
旧密文仍可读），再把所有「仅旧钥可解」的 enc:: 密文重加密为主钥密文，顺带把
历史 plain:: 明文迁成 enc::。单事务、逐行 round-trip 断言后才提交；幂等。

--dry-run  只报密文分布与需重加密/不可解条数，不动任何数据。
--retire   阶段③：前置闸=全库无「仅旧钥可解」且无「环内不可解」的密文，否则拒绝；
           通过则移除主钥以外的旧钥。退役后旧备份不可解，属预期。

用法：.venv/bin/python scripts/rotate_secrets.py [--dry-run|--retire]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select

from app.config import secret_box
from app.db import SessionLocal
from app.models import ModelProfile, PlatformConn, Project

COLUMNS = [
    (ModelProfile, "api_key_enc"),
    (PlatformConn, "password_enc"),
    (Project, "llm_api_key_enc"),
    (Project, "db_password_enc"),
    (Project, "query_password_enc"),
]


def collect(db):
    out = []
    for model, attr in COLUMNS:
        for obj in db.scalars(select(model)).all():
            out.append((obj, attr, getattr(obj, attr) or ""))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="密钥轮换（双钥窗口/重加密/退役）")
    ap.add_argument("--dry-run", action="store_true", help="只报分布，不动数据")
    ap.add_argument("--retire", action="store_true", help="退役旧钥（需先完成重加密）")
    args = ap.parse_args()

    if not secret_box.available:
        print("未安装 cryptography，无法轮换；请先 pip install cryptography")
        return 2

    db = SessionLocal()
    try:
        rows = collect(db)
        tokens = [t for _, _, t in rows]
        enc = [t for t in tokens if t.startswith("enc::")]
        plain = [t for t in tokens if t.startswith("plain::")]
        need = [t for t in enc if secret_box.needs_rotation(t)]
        bad = secret_box.undecryptable(tokens)
        print(f"密文分布: enc={len(enc)} plain={len(plain)} "
              f"需重加密={len(need)} 环内不可解={bad}")
        if args.dry_run:
            return 0
        if args.retire:
            if need or bad:
                print(f"拒绝退役：仍有 {len(need)} 条仅旧钥可解、{bad} 条环内不可解；"
                      f"先跑默认轮换完成重加密")
                return 1
            n = secret_box.retire_old()
            print(f"退役旧钥 {n} 把，密钥环剩 1 把主钥；旧备份自此不可解")
            return 0

        secret_box.add_key()
        changed = 0
        for obj, attr, tok in rows:
            if not tok:
                continue
            if tok.startswith("plain::"):
                new = secret_box.encrypt(tok[len("plain::"):])
            elif tok.startswith("enc::"):
                if not secret_box.needs_rotation(tok):
                    continue
                new = secret_box.rotate_token(tok)
            else:
                continue
            assert secret_box.decrypt(new) == secret_box.decrypt(tok), \
                f"{type(obj).__name__}.{attr} 重加密 round-trip 失败，回滚"
            setattr(obj, attr, new)
            changed += 1
        db.commit()
        print(f"双钥窗口已开（新主钥+旧钥回退）；重加密/迁移 {changed} 条；"
              f"旧钥保留，确认后用 --retire 退役")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())