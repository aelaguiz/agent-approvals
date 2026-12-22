"""The approvals skill has to come back whole after a Claude session compacts."""
import re
from pathlib import Path

SKILL = Path(__file__).parents[1] / "skills/approvals/SKILL.md"
# Claude Code cuts a restored skill at 60,000 characters, without saying so. It drops the front matter
# and adds the skill's folder path at the top, which took 228 characters on a real agent, so leave 300.
LIMIT = 60_000 - 300


def test_skill_survives_compaction_whole():
    body = re.sub(r"\A---\n.*?\n---\n", "", SKILL.read_text(), count=1, flags=re.S)
    assert len(body) <= LIMIT, (
        f"SKILL.md is {len(body) - LIMIT:,} characters too long, so agents would lose its end after compaction. "
        "Move text that only some cards need into skills/approvals/references/ and link to it."
    )
