"""仅供部署人员在原 Cube 内安装经过核验的浏览器发行物。"""

import argparse
import fcntl
import hashlib
import importlib.metadata
import os
import pwd
import runpy
import shutil
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

INSTALLATION = Path("/opt/yuxi-managed-browser")
SHARED = Path("/opt/yuxi-browser/browser_abridge.py").is_file()
ACCOUNT = "yuxi-browser" if SHARED else "managed-browser"
ACCOUNT_HOME = Path("/var/lib/yuxi-browser" if SHARED else "/var/lib/yuxi-managed-browser")


def install(archive: Path, checksum: str) -> None:
    """仅更新客户端目录，保留原安装，不读写用户的浏览器资料。"""
    _check_trusted_installation()
    marker = INSTALLATION / ".archive.sha256"
    if marker.is_file() and marker.read_text().strip() == checksum:
        return

    with TemporaryDirectory(
        dir=INSTALLATION.parent, prefix=".browser-upgrade-"
    ) as temp:
        staged_archive = Path(temp) / "client.tgz"
        shutil.copyfile(archive, staged_archive)
        with staged_archive.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise ValueError("浏览器发行物校验失败")
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode="r:gz") as package:
                package.extractall(temp, filter="data")
        bundle = Path(temp) / "abridge-client-browser"
        _prepare_dependencies(bundle)
        _prepare_account()
        subprocess.run(["chmod", "-R", "a+rX,go-w", str(bundle)], check=True)
        staged_marker = bundle / marker.name
        staged_marker.write_text(checksum + "\n")
        staged_marker.chmod(0o644)
        if not INSTALLATION.exists():
            bundle.rename(INSTALLATION)
            return
        # 每次升级保留独立的回退目录，不能覆盖管理员尚未核验的旧版本。
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        prior = INSTALLATION.with_name(f"{INSTALLATION.name}.before-upgrade-{stamp}")
        INSTALLATION.rename(prior)
        try:
            bundle.rename(INSTALLATION)
        except OSError:
            prior.rename(INSTALLATION)
            raise


def _check_trusted_installation() -> None:
    """旧目录由系统拥有，普通用户的 Chromium 缓存不进入专用进程。"""
    if not INSTALLATION.exists() and not INSTALLATION.is_symlink():
        return
    for entry in (INSTALLATION, INSTALLATION / "chromium"):
        if (
            entry.is_symlink()
            or not entry.is_dir()
            or entry.stat().st_uid != 0
            or entry.stat().st_mode & 0o022
        ):
            raise ValueError("旧浏览器安装或 Chromium 目录不受系统保护")


def _prepare_dependencies(bundle: Path) -> None:
    """复用旧托管模板的可信 Chromium，普通模板用固定 Playwright 下载同版。"""
    validator = Path(__file__).with_name("check_abridge_client.py")
    runpy.run_path(str(validator))["validate"](
        bundle, importlib.metadata.version("playwright")
    )
    if SHARED and (bundle / "adapter_api").read_text().strip() != "1":
        raise ValueError("客户端不支持共享浏览器适配器")
    existing = INSTALLATION / "chromium"
    chromium = bundle / "chromium"
    if existing.is_dir():
        shutil.copytree(existing, chromium, symlinks=True, copy_function=os.link)
    else:
        subprocess.run(
            [sys.executable, "-I", "-m", "playwright", "install", "chromium"],
            env={**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(chromium)},
            check=True,
        )


def _prepare_account() -> None:
    """启用专用账号，只在该账号的浏览器进程全部停止时更新安装。"""
    try:
        account = pwd.getpwnam(ACCOUNT)
    except KeyError:
        subprocess.run(
            [
                "useradd",
                "--system",
                "--create-home",
                "--home-dir",
                str(ACCOUNT_HOME),
                "--shell",
                "/usr/sbin/nologin",
                ACCOUNT,
            ],
            check=True,
        )
        account = pwd.getpwnam(ACCOUNT)
        ACCOUNT_HOME.chmod(0o700)
    if (
        account.pw_uid in {0, pwd.getpwnam("user").pw_uid}
        or Path(account.pw_dir) != ACCOUNT_HOME
        or ACCOUNT_HOME.stat().st_mode & 0o077
    ):
        raise ValueError("浏览器专用账号或私有目录不符合安装要求")
    running = subprocess.run(
        ["pgrep", "-u", str(account.pw_uid)], capture_output=True, check=False
    )
    if running.returncode != 1:
        raise ValueError("请停止浏览器专用账号的进程后再升级")


def main() -> None:
    """在原 VM 的管理员会话中执行，安装期间保持运行环境空闲。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    if os.getuid() != 0:
        parser.exit(1, "升级需要 VM 管理员权限\n")
    try:
        with Path("/run/yuxi-managed-browser-upgrade.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            install(args.archive, args.sha256)
    except ValueError as exc:
        parser.exit(1, f"浏览器升级失败：{exc}\n")
    except (OSError, subprocess.SubprocessError, tarfile.TarError):
        parser.exit(1, "浏览器升级失败，请核对安装目录、依赖及管理员权限\n")


if __name__ == "__main__":
    main()
