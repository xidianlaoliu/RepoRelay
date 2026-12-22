"""显式环境是硬边界。模糊键和自然语言不参与范围推断。"""

ENVIRONMENTS = ("shared", "local", "ci", "test", "production")
RULES = {
    "test.command": ("local", "ci"),
    "deploy.approval": ("test", "production"),
    "python.requires": ("shared",),
    "tests.paths": ("shared",),
    "ruff.width": ("shared",),
}


def canonical(key: str, environment: str | None) -> str:
    # 不传环境的旧 SDK 和历史评测保持原来的两段式分区，CLI 使用三段式。
    if environment is None:
        return key
    if key in {"local.test.command", "ci.test.command"}:
        env, key = key.split(".", 1)
        if env != environment:
            raise ValueError("别名与环境不符，请核对 --env")
    if key.startswith("custom.") and len(key) > 7:
        return key
    allowed = RULES.get(key)
    if not allowed:
        raise ValueError("未知约定。请使用标准键；自定义键请加 custom. 前缀")
    if environment not in allowed:
        raise ValueError("请明确适用环境，使用 --env " + " 或 ".join(allowed))
    return key
