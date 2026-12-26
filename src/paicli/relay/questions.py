"""子问以原文分行传递，不让模型生成新的检索条件或授权。"""

from __future__ import annotations

from collections import Counter


def parse_parts(lines: str) -> tuple[str, ...]:
    """每行一问，按原顺序编号。限制整题长度以匹配 rank 的 512 字符上限。"""
    parts = tuple(
        line.strip(" ") for line in lines.replace("\r\n", "\n").removesuffix("\n").split("\n")
    )
    if not 1 <= len(parts) <= 4 or any(not q or not q.isprintable() for q in parts):
        raise ValueError("多问输入须为 1–4 个非空行，每行只含可打印字符")
    if len(" ".join(parts)) > 512:
        raise ValueError("多问输入合并后最多 512 个字符")
    return parts


def verify_split(question: str, proposed: object) -> tuple[str, ...]:
    """逐段消费实际原文，仅允许边界处的空格变成换行。"""
    if not isinstance(proposed, list) or not 1 <= len(proposed) <= 4:
        raise ValueError("分行数量错误")
    remaining = question.strip(" ")
    parts = []
    for value in proposed:
        if not isinstance(value, str) or not value.isprintable():
            raise ValueError("分行内容错误")
        part = value.strip(" ")
        if not part or not remaining.startswith(part):
            raise ValueError("分行与原文不符")
        tail = remaining[len(part) :]
        if tail and not tail.startswith(" ") and part[-1] not in "。？！；，、?!;":
            raise ValueError("分行位置可能截断标识符")
        remaining = tail.lstrip(" ")
        parts.append(part)
    if remaining:
        raise ValueError("分行遗漏原文")
    return parse_parts("\n".join(parts))


def coverage_report(coverage: dict[str, list[str]]) -> dict:
    """同一分区、同一时刻，一个规范键只对应一个有效版本。换组名不会变出新依据。"""
    facts = {part: {ref.split("/", 1)[1] for ref in refs} for part, refs in coverage.items()}
    counts = Counter(key for keys in facts.values() for key in keys)
    return {
        "coverage": coverage,
        "missing": [part for part, keys in facts.items() if not keys],
        "shared_only": [
            part for part, keys in facts.items() if keys and all(counts[key] > 1 for key in keys)
        ],
    }
