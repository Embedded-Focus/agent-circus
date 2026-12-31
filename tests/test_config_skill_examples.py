"""Keep the published agent-circus-config skill in step with the code.

Agents copy the examples of the skill into the configuration of a user, so an
example that agent-circus rejects breaks the project of that user.
"""

import re
import tomllib
from pathlib import Path

import pytest

import agent_circus
from agent_circus.config import parse_config

SKILL_DIR = Path(__file__).parent.parent / ".agents/skills/agent-circus-config"
SETTINGS = SKILL_DIR / "references" / "settings.md"
HARNESSES_DIR = Path(agent_circus.__file__).parent / "harnesses"


def _toml_examples() -> list[tuple[str, str]]:
    """Return ``(id, text)`` for every ``toml`` block of the skill.

    :returns: The examples in file order. The ID names the file and the line
        of the opening fence, so a failure points to its source.
    """
    examples = []
    for path in (SKILL_DIR / "SKILL.md", SETTINGS):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(
            r"^``` toml\n(.*?)^```$", text, re.MULTILINE | re.DOTALL
        ):
            line = text.count("\n", 0, match.start()) + 1
            examples.append((f"{path.name}:{line}", match.group(1)))
    return examples


EXAMPLES = _toml_examples()


def test_toml_examples_exist() -> None:
    # A changed fence style would otherwise leave the test below without cases.
    assert len(EXAMPLES) > 5


@pytest.mark.parametrize(
    "example", [text for _, text in EXAMPLES], ids=[name for name, _ in EXAMPLES]
)
def test_toml_example_is_valid_configuration(example: str) -> None:
    parse_config(tomllib.loads(example))


def test_harness_table_lists_all_builtin_harnesses() -> None:
    table = SETTINGS.read_text(encoding="utf-8")
    listed = set(
        re.findall(
            r"^\| `([a-z-]+)` \| `[a-z]+` \| (?:Yes|No) \|$", table, re.MULTILINE
        )
    )
    builtin = {path.parent.name for path in HARNESSES_DIR.glob("*/harness.toml")}
    assert listed == builtin
