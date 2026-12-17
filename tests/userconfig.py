"""Writing the person's own TrueQuery config in tests (conftest points
HOME and XDG_CONFIG_HOME at a throwaway home)."""

from __future__ import annotations

from pathlib import Path


def allow_write_role_for(root: Path, name: str = "shop_pg") -> Path:
    """Let connection `name` of the project in `root` use a database user
    that can write, the only way there is: the person's own config.
    Returns the config's path."""
    import os

    import yaml
    path = Path(os.environ["XDG_CONFIG_HOME"]) / "truequery" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    allowed = data.setdefault("allow_write_role", {})
    allowed.setdefault(os.path.realpath(root), []).append(name)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path
