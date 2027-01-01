"""在宿主通过真实 BuildKit 验证私有输入的构建隔离。"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

INIT_TEMPORARIES = (
    ".env.init.abcdefgh/config",
    ".env.prod.init.abcdefgh/original",
    ".env.init.0123456789abcdef0123456789abcdef",
)


class DockerBuildContextTests(unittest.TestCase):
    """合成凭据只存在于临时上下文，不读取部署数据。"""

    def test_git_excludes_configuration_copies_during_initialization(self):
        """初始化进程尚未清理时，原件和候选配置也不能进入版本库。"""
        with tempfile.TemporaryDirectory(prefix="yuxi-ignore-") as directory:
            root = Path(directory)
            rules = Path(__file__).resolve().parents[2] / ".gitignore"
            (root / ".gitignore").write_bytes(rules.read_bytes())
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            ignored = subprocess.run(
                [
                    "git",
                    "-c",
                    f"core.excludesFile={os.devnull}",
                    "check-ignore",
                    "--no-index",
                    *INIT_TEMPORARIES,
                    ".env.template",
                ],
                cwd=root,
                capture_output=True,
                text=True,
            )
            self.assertCountEqual(ignored.stdout.splitlines(), INIT_TEMPORARIES)

    def test_private_inputs_are_excluded_and_missing_guard_admits_them(self):
        """实际 COPY 必须拒绝私有文件，移除排除规则后负控成功。"""
        ignore_rules = (
            Path(__file__).resolve().parents[2] / ".dockerignore"
        ).read_bytes()
        with tempfile.TemporaryDirectory(prefix="yuxi-build-context-") as directory:
            context = Path(directory)
            ignore_file = context / ".dockerignore"
            ignore_file.write_bytes(ignore_rules)
            for filename in (
                ".env",
                ".env.prod",
                *INIT_TEMPORARIES,
                "backend/test/.env.test",
                ".yuxi/runtime-secret",
                ".yuxi-identity/test-signing-key.pem",
                "settings/.yuxi-identity/test-signing-key.pem",
                ".playwright-cli/credentials.json",
            ):
                with self.subTest(filename=filename):
                    private_file = context / filename
                    private_file.parent.mkdir(parents=True, exist_ok=True)
                    private_file.write_text("synthetic-private-sentinel\n")
                    result = self._copy_file(context, filename)
                    self.assertNotEqual(
                        result.returncode, 0, f"{filename} entered the build context"
                    )
                    self.assertIn("not found", result.stderr)

            ignore_file.write_text("")
            result = self._copy_file(context, ".env")
            self.assertEqual(result.returncode, 0, result.stderr)

    def _copy_file(self, context: Path, filename: str) -> subprocess.CompletedProcess:
        """用无基础镜像、无网络的最小构建探测 COPY 边界。"""
        return subprocess.run(
            ["docker", "build", "--progress", "plain", "-f", "-", str(context)],
            input=f"FROM scratch\nCOPY {filename} /sentinel\n",
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
