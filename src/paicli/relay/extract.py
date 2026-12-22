"""只提取确定性字段。预览确认绑定原文件，长期复核绑定已确认字段。"""

import hashlib
import json
import os
import stat
import tomllib
from pathlib import Path

_MAX_BYTES = 2_000_000
_SCHEMA_VERSION = 1


def _read(root: Path) -> bytes:
    path = root / "pyproject.toml"
    try:
        if root.is_symlink() or path.is_symlink() or not path.is_file():
            raise ValueError("需要项目内的普通 pyproject.toml 文件")

        def open_regular(name: str, flags: int) -> int:
            # 支持时在打开文件的瞬间再次拒绝符号链接；避免等待被替换的管道。
            return os.open(
                name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            )

        with open(path, "rb", opener=open_regular) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                raise ValueError("pyproject.toml 须为不超过 2 MB 的普通文件")
            raw = stream.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise ValueError("pyproject.toml 超过 2 MB")
            return raw
    except OSError as exc:
        raise ValueError("无法读取 pyproject.toml") from exc


def _parse(root: Path) -> tuple[str, dict[str, tuple[str, str]]]:
    raw = _read(root)
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("无效的 UTF-8 或 TOML 配置") from exc
    fields: dict[str, tuple[str, str]] = {}

    def field(*parts: str):
        value = data
        for part in parts:
            if not isinstance(value, dict):
                return None
            value = value.get(part)
        return value

    def add(key: str, value: str | int | list[str], text: str) -> None:
        if not text.isprintable() or len(text) > 2048:
            return
        # 直接对解析后的类型和值编码。列表顺序和分隔边界都必须保留。
        payload = json.dumps(
            [_SCHEMA_VERSION, key, value], ensure_ascii=False, separators=(",", ":")
        )
        fields[key] = text, hashlib.sha256(payload.encode("utf-8")).hexdigest()

    version = field("project", "requires-python")
    if isinstance(version, str) and version.strip():
        add("python.requires", version, f"项目要求的 Python 版本：{version}")
    tests = field("tool", "pytest", "ini_options", "testpaths")
    if isinstance(tests, list) and tests and all(isinstance(v, str) and v.strip() for v in tests):
        add("tests.paths", tests, "pytest 默认测试目录：" + "、".join(tests))
    width = field("tool", "ruff", "line-length")
    if type(width) is int and width > 0:
        add("ruff.width", width, f"Ruff 代码格式行宽：{width}")
    return hashlib.sha256(raw).hexdigest(), fields


def propose(root: Path) -> tuple[str, dict[str, str]]:
    digest, fields = _parse(root)
    return digest, {key: text for key, (text, _) in fields.items()}


def reviewed_field(root: Path, key: str) -> tuple[str, str, str]:
    """同一快照的文件摘要、字段展示文本、字段证据摘要，供确认时交叉核验。"""
    digest, fields = _parse(root)
    if key not in fields:
        raise ValueError("pyproject.toml 字段缺失、格式无效或不受支持")
    text, fingerprint = fields[key]
    return digest, text, fingerprint


def evidence_digest(root: Path, key: str) -> str:
    """按已确认的键复核，不因注释、排版和其他字段变化而失效。"""
    return reviewed_field(root, key)[2]
