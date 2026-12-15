"""
test_agent_pointers.py — Agent instruction pointer files (#244).

The org standard (combsmith/.github ``standards/agent-standards.md``) makes
``AGENTS.md`` the single source of agent instructions. ``CLAUDE.md`` and
``GEMINI.md`` must be exactly the one line ``@AGENTS.md``, and
``.github/copilot-instructions.md`` must be the short org pointer file, so every
harness reads the same instructions. Repository-specific rules live in
``AGENTS.md`` or in topic docs under ``docs/`` that ``AGENTS.md`` points to.

These checks only read files in the working tree, so they are hermetic.
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
POINTER = "@AGENTS.md\n"
AGENTS_MAX_BYTES = 16 * 1024
COPILOT_MAX_BYTES = 2 * 1024
DOC_LINK = re.compile(r"\]\((docs/[^)#\s]+\.md)\)")


class AgentPointerFileTests(unittest.TestCase):
    def test_claude_md_is_exact_pointer(self):
        self.assertEqual((REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8"), POINTER)

    def test_gemini_md_is_exact_pointer(self):
        self.assertEqual((REPO_ROOT / "GEMINI.md").read_text(encoding="utf-8"), POINTER)

    def test_copilot_instructions_is_short_agents_pointer(self):
        text = (REPO_ROOT / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")
        self.assertLess(len(text.encode("utf-8")), COPILOT_MAX_BYTES)
        self.assertIn("(../AGENTS.md)", text)
        self.assertIn("Do not add rules to this file.", text)

    def test_agents_md_stays_under_size_limit(self):
        self.assertLess((REPO_ROOT / "AGENTS.md").stat().st_size, AGENTS_MAX_BYTES)

    def test_agents_md_points_to_existing_topic_docs(self):
        text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        targets = set(DOC_LINK.findall(text))
        for required in (
            "docs/claude-code-settings.md",
            "docs/developer-quick-reference.md",
        ):
            self.assertIn(required, targets)
        for target in sorted(targets):
            with self.subTest(target=target):
                self.assertTrue((REPO_ROOT / target).is_file(), target)


if __name__ == "__main__":
    unittest.main()
