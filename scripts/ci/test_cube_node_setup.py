"""验证官方安装入口和 Yuxi 模板。"""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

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

    def test_cube_client_matches_abridge_server(self):
        """升级服务端时同步更新默认模板的客户端版本和发行包摘要。"""
        server = (ROOT / "docker/abridge.yml").read_text()
        template = (SETUP.parent / "Dockerfile.user").read_text()
        versions = re.findall(r"ghcr.io/xerrors/abridge:(\d+\.\d+\.\d+)@sha256:", server)
        self.assertEqual(len(versions), 1)
        version = versions[0]
        archive = f"https://github.com/xerrors/aBridge/releases/download/v{version}/abridge-client-browser-{version}-linux.tar.gz"
        self.assertRegex(template.replace("\\\n", " "), rf"ADD --checksum=sha256:[a-f0-9]{{64}}\s+{re.escape(archive)}\s")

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
                result = subprocess.run(["bash", script], env={**env, **overrides}, capture_output=True, timeout=5, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(result.stdout)
            env.update(CUBE_TEST_ISOLATED_TOPOLOGY="1", CUBE_ENDPOINT="http://node:3000")
            result = subprocess.run(["bash", script, "test.py"], env=env, check=True, capture_output=True, text=True, timeout=5)
            args = result.stdout.splitlines()
            self.assertIn("CUBE_API_KEY", args)
            self.assertNotIn("test-key", result.stdout)
            self.assertEqual(args[-2:], ["pytest", "test.py"])


if __name__ == "__main__":
    unittest.main()
