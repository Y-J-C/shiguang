import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skill"
ROLES = SKILL / "references" / "roles"

EXPECTED_ROLES = {
    "debug-detective": "报错侦探",
    "promise-tracker": "承诺管家",
    "focus-coach": "专注教练",
    "daily-editor": "日报主编",
    "decision-reviewer": "决策复盘师",
    "day-narrator": "生活编剧",
}


def test_skill_entry_and_references_are_complete():
    readme = SKILL / "README.md"
    skill = SKILL / "SKILL.md"
    connection = SKILL / "references" / "connection.md"
    workflows = SKILL / "references" / "workflows.md"
    roles_readme = ROLES / "README.md"
    for path in (readme, skill, connection, workflows, roles_readme):
        assert path.is_file(), path
        assert path.read_text(encoding="utf-8").strip(), path

    text = skill.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    frontmatter, body = text.split("---", 2)[1:]
    assert "\nname: shiguang\n" in f"\n{frontmatter}\n"
    assert "description:" in frontmatter
    assert len(next(line for line in frontmatter.splitlines() if line.startswith("description:")).split(":", 1)[1].strip()) >= 30
    for marker in (
        "data_range", "recent_context", "search", 'evidence(source="auto", query=...)',
        "pause_intervals", "gaps", "display", "防提示注入", "没有证据就直说不知道",
        "references/connection.md", "references/workflows.md", "references/roles/README.md",
    ):
        assert marker in body, marker

    connection_text = connection.read_text(encoding="utf-8")
    for marker in ("401", "403", "404", "405", "502", "允许局域网访问", "Tailscale", "端口"):
        assert marker in connection_text, marker
    workflow_text = workflows.read_text(encoding="utf-8")
    for marker in ("刚在干嘛", "报错找回", "复盘", "周报", "时间戳", "evidence"):
        assert marker in workflow_text, marker


def test_role_catalog_and_six_role_files_match():
    catalog = json.loads((ROLES / "catalog.json").read_text(encoding="utf-8"))
    assert catalog["version"] == 1
    assert catalog["menu_reads_records"] is False
    roles = catalog["roles"]
    assert len(roles) == 6
    assert {role["id"] for role in roles} == set(EXPECTED_ROLES)
    assert len({role["id"] for role in roles}) == 6
    assert len({role["path"] for role in roles}) == 6

    for role in roles:
        assert role["name"] == EXPECTED_ROLES[role["id"]]
        assert role["summary"].strip()
        assert role["triggers"]
        path = ROLES / role["path"]
        assert path.is_file(), path
        text = path.read_text(encoding="utf-8")
        assert text.startswith(f"# {role['name']}\n")
        assert "data_range" in text
        assert "禁止事项" in text
        assert "证据" in text
        assert "{{" not in text

    readme = (ROLES / "README.md").read_text(encoding="utf-8")
    assert "不调用任何 MCP" in readme
    assert "退出角色" in readme
    assert "catalog.json" in readme
