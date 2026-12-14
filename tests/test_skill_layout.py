from __future__ import annotations

import re
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = REPO_ROOT / ".opencode" / "skills" / "find-problem" / "SKILL.md"


def test_find_problem_skill_has_valid_named_frontmatter() -> None:
    assert SKILL_PATH.is_file()

    content = SKILL_PATH.read_text(encoding="utf-8")
    match = re.match(r"\\A---\\r?\\n(.*?)\\r?\\n---(?:\\r?\\n|$)", content, re.DOTALL)
    assert match is not None, "Skill must start with a YAML frontmatter block"

    frontmatter = yaml.safe_load(match.group(1))
    assert isinstance(frontmatter, dict)
    assert frontmatter.get("name") == "find-problem"
    description = frontmatter.get("description")
    assert isinstance(description, str) and description.strip()


def test_repository_root_has_no_unscoped_skill_file() -> None:
    assert not (REPO_ROOT / "SKILL.md").exists()
