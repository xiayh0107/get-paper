"""Contract tests guaranteeing skills/get-paper/ stays strictly aligned with the CLI."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import typer.main
import yaml

from get_paper.cli.app import app
from get_paper.config import LiteratureConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO_ROOT / "skills" / "get-paper"


def _param_flags(cmd: object) -> set[str]:
    flags: set[str] = set()
    for p in getattr(cmd, "params", []):
        flags.update(getattr(p, "opts", []))
        flags.update(getattr(p, "secondary_opts", []))
    return flags


def test_skill_frontmatter_references_and_template() -> None:
    skill_md = SKILL_DIR / "SKILL.md"
    assert skill_md.is_file()
    text = skill_md.read_text(encoding="utf-8")

    # Validate YAML frontmatter
    m = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
    assert m is not None, "SKILL.md must start with YAML frontmatter"
    fm = yaml.safe_load(m.group(1))
    assert fm["name"] == "get-paper"
    assert isinstance(fm["description"], str) and len(fm["description"]) > 40

    # Validate all relative markdown links resolve to existing files
    for link in re.findall(r"\]\(\./([^)]+)\)", text):
        assert (SKILL_DIR / link).is_file(), f"Broken relative link in SKILL.md: ./{link}"

    # Validate bundled starter template passes Pydantic LiteratureConfig validation
    template_path = SKILL_DIR / "assets" / "literature.template.yml"
    assert template_path.is_file()
    raw = yaml.safe_load(template_path.read_text(encoding="utf-8"))
    cfg = LiteratureConfig.model_validate(raw)
    assert cfg.project == "agentic-literature-review"


def test_skill_cli_commands_and_flags_exist() -> None:
    """Every `get-paper <cmd> --flag` example in SKILL.md and references must exist on the real Typer CLI."""
    root = typer.main.get_command(app)
    root_commands = getattr(root, "commands", {})

    # Extract CLI invocations from fenced bash blocks and inline backtick code spans
    snippets: list[str] = []
    md_files = [SKILL_DIR / "SKILL.md", SKILL_DIR / "references" / "arxiv-and-oa-guide.md"]
    for md_path in md_files:
        text = md_path.read_text(encoding="utf-8")
        body = re.sub(r"^---\n.*?\n---\n", "", text, count=1, flags=re.DOTALL)
        for block in re.findall(r"```bash\n(.*?)```", body, flags=re.DOTALL):
            for line in block.splitlines():
                line = line.strip()
                if line.startswith("get-paper "):
                    snippets.append(line.removeprefix("get-paper ").strip())
        for span in re.findall(r"`get-paper[ \t]+([^`]+)`", body):
            snippets.append(span.strip())

    assert len(snippets) >= 10

    for raw_args in snippets:
        try:
            tokens = shlex.split(raw_args)
        except ValueError:
            continue
        if not tokens:
            continue

        # Handle root --version
        if tokens[0] in ("--version", "-V"):
            assert tokens[0] in _param_flags(root)
            continue

        cmd_name = tokens[0]
        assert cmd_name in root_commands, (
            f"SKILL.md references unknown command: `get-paper {cmd_name}`"
        )
        cmd = root_commands[cmd_name]

        rest = tokens[1:]
        sub_commands = getattr(cmd, "commands", None)
        if sub_commands and rest and not rest[0].startswith("-"):
            sub_name = rest[0]
            assert sub_name in sub_commands, (
                f"SKILL.md references unknown subcommand: `get-paper {cmd_name} {sub_name}`"
            )
            cmd = sub_commands[sub_name]
            rest = rest[1:]

        valid_opts = _param_flags(cmd)
        for tok in rest:
            if tok.startswith("--"):
                flag = tok.split("=", 1)[0]
                assert flag in valid_opts, (
                    f"SKILL.md references unknown flag `{flag}` for command `{cmd_name}` "
                    f"(valid: {sorted(valid_opts)})"
                )
