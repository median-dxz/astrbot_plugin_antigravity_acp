"""Locate the installed Antigravity CLI; never download or modify its binaries."""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def resolve_command(command: str) -> Path:
    executable = shutil.which(command)
    if executable:
        return Path(executable)
    if command == "agy" and os.name == "nt":
        installed = Path.home() / "AppData/Local/agy/bin/agy.exe"
        if installed.is_file():
            return installed
    raise FileNotFoundError(f"找不到 Antigravity CLI：{command}。请安装 CLI 或配置 command 为 agy.exe 的完整路径。")


def build_env(proxy_url: str | None) -> dict[str, str]:
    env = os.environ.copy()
    if proxy_url:
        env.update(HTTP_PROXY=proxy_url, HTTPS_PROXY=proxy_url, ALL_PROXY=proxy_url)
        env["NO_PROXY"] = "127.0.0.1,localhost"
    return env
