"""由 Compose 一次性生成并持久化 aBridge 凭据，每个服务只挂载其需要的卷。"""

import os
import secrets
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def _signing_key() -> bytes:
    return rsa.generate_private_key(public_exponent=65537, key_size=3072).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def initialize(root: Path, *, owner: int = 1000) -> None:
    """先在卷内完整写入再以硬链接发布，重试或并行启动都保留首次安装的凭据。"""
    for name in ("identity", "client", "admin", "host"):
        directory = root / f"abridge-{name}"
        destination = directory / ("provider.pem" if name == "identity" else "token")
        if destination.exists():
            continue
        contents = _signing_key() if name == "identity" else secrets.token_urlsafe(48).encode()
        with tempfile.NamedTemporaryFile(dir=directory) as pending:
            pending.write(contents)
            pending.flush()
            os.fchown(pending.fileno(), owner, -1)
            os.fchmod(pending.fileno(), 0o400)
            try:
                os.link(pending.name, destination)
            except FileExistsError:
                pass


if __name__ == "__main__":
    initialize(Path("/run"))
