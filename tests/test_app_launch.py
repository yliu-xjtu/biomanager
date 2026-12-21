"""启动和打包检查需要使用临时文献库，不能改变用户配置或启动目录。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class LaunchTests(unittest.TestCase):
    def test_self_test_from_unrelated_directory_is_isolated(self):
        entry = Path(__file__).resolve().parents[1] / "app/app.py"
        with tempfile.TemporaryDirectory(prefix="启动 目录 ") as directory:
            root = Path(directory)
            config = root / "偏好"
            config.mkdir()
            original = config / "app_config.json"
            original.write_text("{}", encoding="utf-8")
            env = dict(os.environ, BIOMANAGER_DATA_DIR=str(config), QT_QPA_PLATFORM="offscreen")
            env.pop("PYTHONPATH", None)
            for options in ([], ["--english"]):
                result = subprocess.run(
                    [sys.executable, str(entry), "--smoke-test", *options], cwd=root, env=env,
                    capture_output=True, timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(original.read_text(encoding="utf-8"), "{}")
            self.assertEqual(list(root.iterdir()), [config])
            self.assertEqual(list(config.iterdir()), [original])
