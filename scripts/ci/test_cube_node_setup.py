"""验证官方安装入口和 Yuxi 模板探针。"""

import os
import re
import runpy
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SETUP = ROOT / "docker/cube/setup-node.sh"


class CubeNodeSetupTest(unittest.TestCase):
    """保持一键入口与官方发行包一致。"""

    def test_sandbox_images_pin_the_same_skills_cli(self):
        """两个独立构建入口都要提供同一版 CLI，避免解析与执行行为漂移。"""
        images = (ROOT / "docker/sandbox.Dockerfile", SETUP.parent / "Dockerfile.user")
        versions = [re.findall(r"\bskills@(\d+\.\d+\.\d+)\b", image.read_text()) for image in images]
        self.assertEqual(len(versions[0]), 1)
        self.assertEqual(*versions)

    def test_installer_uses_official_bundle(self):
        """安装过程不改写发行包，不调整节点配额。"""
        subprocess.run(["bash", "-n", SETUP], check=True)
        setup = SETUP.read_text()
        self.assertIn('bash "$release/install.sh" --yes', setup)
        self.assertNotIn("ONE_CLICK_PACKAGE_TAR", setup)
        self.assertNotIn("cubeopscli", setup)
        self.assertNotIn("kernel-cmdline", (SETUP.parent / "build-template.sh").read_text())

    def test_cube_tests_require_explicit_isolation_and_private_endpoint(self):
        """缺失专用拓扑或地址时拒绝执行，凭据不能出现在 Docker 命令参数中。"""
        with tempfile.TemporaryDirectory() as directory:
            docker = Path(directory) / "docker"
            docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            docker.chmod(0o700)
            env = {"PATH": f"{directory}:{os.environ['PATH']}", "CUBE_API_KEY": "test-key"}
            script = ROOT / "scripts/ci/run_cube_tests.sh"
            for overrides in ({}, {"CUBE_TEST_ISOLATED_TOPOLOGY": "1"}, {"CUBE_ENDPOINT": "http://node:3000"}):
                result = subprocess.run(["bash", script], env={**env, **overrides}, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
            env.update(CUBE_TEST_ISOLATED_TOPOLOGY="1", CUBE_ENDPOINT="http://node:3000")
            result = subprocess.run(["bash", script, "test.py"], env=env, check=True, capture_output=True, text=True, timeout=5)
            args = result.stdout.splitlines()
            self.assertIn("CUBE_API_KEY", args)
            self.assertNotIn("test-key", result.stdout)
            self.assertEqual(args[-2:], ["pytest", "test.py"])


class BrowserProbeTest(unittest.TestCase):
    """普通模板只允许替换受保护的默认探针。"""

    def test_upgrade_replaces_only_the_trusted_idle_probe(self):
        """保留未知和可写的入口，合法入口可切换到浏览器探针并重复核对。"""
        module = runpy.run_path(str(ROOT / "scripts/abridge/upgrade-managed-browser.py"))
        prepare = module["_prepare_probe_entry"]
        original = Path.lstat

        def owned_by_root(path):
            """沿用临时目录的真实类型和权限，模拟管理员拥有文件。"""
            fields = list(original(path))
            fields[stat.ST_UID] = 0
            return os.stat_result(fields)

        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "lstat", owned_by_root):
            probe = Path(directory) / "libexec/yuxi/vm-service-status"
            target = Path(directory) / "browser-status"
            prepare.__globals__["PROBE"] = probe
            self.assertFalse(prepare(target))
            for content, mode in ((b"custom", 0o700), (module["IDLE_PROBE"], 0o777)):
                probe.write_bytes(content)
                probe.chmod(mode)
                with self.assertRaisesRegex(ValueError, "已被占用"):
                    prepare(target)
                self.assertEqual(probe.read_bytes(), content)
            probe.chmod(0o700)
            self.assertFalse(prepare(target))
            module["_publish_probe"](target)
            self.assertTrue(prepare(target))
            self.assertEqual(probe.readlink(), target)


if __name__ == "__main__":
    unittest.main()
