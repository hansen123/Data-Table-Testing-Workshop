"""密钥轮换回归：双钥窗口、重加密、退役前置闸、plain:: 迁移、幂等。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import SecretBox


class SecretRotationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ring = self.root / ".secret_keys"
        self.legacy = self.root / ".llm_key"
        self.box = SecretBox(self.ring, legacy_path=self.legacy)

    def tearDown(self):
        self._tmp.cleanup()

    def test_roundtrip_and_mask(self):
        tok = self.box.encrypt("sk-secret-12345678")
        self.assertTrue(tok.startswith("enc::"))
        self.assertEqual(self.box.decrypt(tok), "sk-secret-12345678")
        self.assertEqual(self.box.mask(tok), "sk-****5678")

    def test_legacy_single_key_migrated_into_ring(self):
        from cryptography.fernet import Fernet
        old = Fernet.generate_key()
        self.legacy.write_bytes(old)
        legacy_tok = "enc::" + Fernet(old).encrypt(b"legacy-key").decode()
        ring2 = self.root / ".secret_keys_fresh"   # 环不存在才触发旧单钥迁移
        box = SecretBox(ring2, legacy_path=self.legacy)
        self.assertTrue(ring2.exists())
        self.assertFalse(self.legacy.exists())          # 旧文件改名留存
        self.assertTrue((self.root / ".llm_key.migrated").exists())
        self.assertEqual(box.decrypt(legacy_tok), "legacy-key")

    def test_dual_window_old_ciphertext_still_readable(self):
        tok = self.box.encrypt("key-A")
        self.box.add_key()                              # 阶段①：新主钥+旧钥回退
        self.assertEqual(self.box.decrypt(tok), "key-A")
        self.assertTrue(self.box.needs_rotation(tok))   # 仍由旧钥加密
        self.assertEqual(self.box.decrypt(self.box.encrypt("key-B")), "key-B")

    def test_rotate_then_retire_old_key_gone(self):
        tok = self.box.encrypt("key-A")
        self.box.add_key()
        new = self.box.rotate_token(tok)                # 阶段②
        self.assertTrue(self.box.primary_ok(new))
        self.assertFalse(self.box.needs_rotation(new))
        self.box.retire_old()                           # 阶段③
        self.assertEqual(self.box.decrypt(new), "key-A")
        self.assertEqual(self.box.decrypt(tok), "")     # 旧钥已退役
        self.assertEqual(self.box.undecryptable([tok]), 1)

    def test_retire_gate_predicate_before_rotation(self):
        tok = self.box.encrypt("key-A")
        self.box.add_key()
        # 未重加密时 needs_rotation 为真 → 脚本 --retire 的前置闸应拒绝
        self.assertTrue(self.box.needs_rotation(tok))
        tok = self.box.rotate_token(tok)
        self.assertFalse(self.box.needs_rotation(tok))

    def test_plain_prefix_readable_and_migratable(self):
        self.assertEqual(self.box.decrypt("plain::old-plain"), "old-plain")
        migrated = self.box.encrypt(self.box.decrypt("plain::old-plain"))
        self.assertTrue(migrated.startswith("enc::"))
        self.assertEqual(self.box.decrypt(migrated), "old-plain")

    def test_rotate_idempotent(self):
        tok = self.box.encrypt("key-A")
        self.box.add_key()
        once = self.box.rotate_token(tok)
        twice = self.box.rotate_token(once)
        self.assertEqual(self.box.decrypt(twice), "key-A")
        self.assertFalse(self.box.needs_rotation(twice))

    def test_empty_and_unknown_tokens(self):
        self.assertEqual(self.box.decrypt(""), "")
        self.assertEqual(self.box.encrypt(""), "")
        self.assertEqual(self.box.rotate_token(""), "")
        self.assertFalse(self.box.needs_rotation(""))
        self.assertEqual(self.box.undecryptable(["", "plain::x"]), 0)


class RotateScriptTest(unittest.TestCase):
    """脚本级端到端：临时库+临时密钥环，验证 DB 重加密循环与退役前置闸。"""

    def setUp(self):
        import sys
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool
        from app import models
        from scripts import rotate_secrets
        self.mod = rotate_secrets
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.box = SecretBox(self.root / ".secret_keys")
        self.eng = create_engine("sqlite://", connect_args={"check_same_thread": False},
                                 poolclass=StaticPool, future=True)
        models.Base.metadata.create_all(self.eng)
        self.Session = sessionmaker(bind=self.eng, autoflush=False,
                                    expire_on_commit=False, future=True)
        self._saved = (self.mod.SessionLocal, self.mod.secret_box, sys.argv)
        self.mod.SessionLocal = self.Session
        self.mod.secret_box = self.box

    def tearDown(self):
        import sys
        self.mod.SessionLocal, self.mod.secret_box, sys.argv = self._saved
        self.eng.dispose()
        self._tmp.cleanup()

    def _seed(self):
        from app.models import ModelProfile, Project
        db = self.Session()
        self.tok = self.box.encrypt("key-A")
        db.add(ModelProfile(name="m", api_key_enc=self.tok))
        db.add(Project(name="p", llm_api_key_enc="plain::old", db_password_enc=self.tok))
        db.commit()
        db.close()

    def _run(self, *argv):
        import sys
        sys.argv = ["rotate_secrets.py", *argv]
        return self.mod.main()

    def test_default_rotates_and_migrates_then_retire_ok(self):
        from sqlalchemy import select
        from app.models import ModelProfile, Project
        self._seed()
        self.assertEqual(self._run(), 0)                 # ①+②
        db = self.Session()
        m = db.scalars(select(ModelProfile)).one()
        p = db.scalars(select(Project)).one()
        self.assertTrue(self.box.primary_ok(m.api_key_enc))
        self.assertTrue(self.box.primary_ok(p.db_password_enc))
        self.assertTrue(p.llm_api_key_enc.startswith("enc::"))   # plain:: 已迁移
        self.assertEqual(self.box.decrypt(p.llm_api_key_enc), "old")
        self.assertEqual(self.box.decrypt(m.api_key_enc), "key-A")
        db.close()
        self.assertEqual(self._run("--retire"), 0)       # ③ 前置闸通过
        self.assertEqual(self.box.decrypt(m.api_key_enc), "key-A")

    def test_retire_refused_before_reencryption(self):
        self._seed()
        self.box.add_key()                               # 只开双钥窗口，未重加密
        self.assertEqual(self._run("--retire"), 1)       # 前置闸拒绝
        self.assertEqual(self.box.decrypt(self.tok), "key-A")   # 旧密文仍可读

    def test_dry_run_no_mutation(self):
        self._seed()
        before = self.tok
        self.assertEqual(self._run("--dry-run"), 0)
        db = self.Session()
        from app.models import ModelProfile
        from sqlalchemy import select
        m = db.scalars(select(ModelProfile)).one()
        self.assertEqual(m.api_key_enc, before)          # 未动数据
        db.close()


if __name__ == "__main__":
    unittest.main()