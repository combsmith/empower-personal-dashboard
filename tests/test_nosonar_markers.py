"""
test_nosonar_markers.py — Inline SonarCloud suppression marker policy (#229).

The org suppression policy (combsmith/.github standards/ci-standards.md
"SonarCloud suppression policy") requires every inline suppression marker in
Python to open its comment, name the rule as a bare ID in parentheses
(sonar-python ignores prefixed keys such as ``python:S1234``), and give a
reason after it. A bare marker silences every rule on its line, so it is
rejected. Prose comments that mention the keyword are treated as markers too.

This test tokenizes the package and test sources (comments only, never string
literals) so it is hermetic and runs offline.
"""

import io
import re
import tokenize
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCANNED_DIRS = ("empower_personal_dashboard", "tests")

# Built by concatenation so this file holds no literal marker keyword.
KEYWORD = "NO" + "SONAR"
VALID_MARKER = re.compile(
    r"^#[ \t]*" + KEYWORD + r"\((?P<keys>[^)]*)\)(?P<reason>.*)$"
)
BARE_RULE_ID = re.compile(r"^[A-Za-z0-9]+$")


def marker_violations(source, path="<memory>"):
    """Return ``"<path>:<line>: <message>"`` for each invalid marker comment."""
    violations = []
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    for tok in tokens:
        if tok.type != tokenize.COMMENT or KEYWORD not in tok.string:
            continue
        where = "%s:%d" % (path, tok.start[0])
        comment = tok.string
        match = VALID_MARKER.match(comment)
        if match is None:
            violations.append("%s: marker must open the comment as %s(S1234) <reason>" % (where, KEYWORD))
            continue
        if comment.count(KEYWORD) != 1:
            violations.append("%s: only one marker allowed per comment" % where)
            continue
        keys = [k.strip() for k in match.group("keys").split(",")]
        if not keys or any(not BARE_RULE_ID.match(k) for k in keys):
            violations.append("%s: Python rule keys must be bare IDs, e.g. S1234" % where)
            continue
        reason = match.group("reason")
        if not reason[:1].isspace() or not re.search(r"[A-Za-z0-9]", reason):
            violations.append("%s: marker needs a reason after the rule" % where)
    return violations


class TestMarkerChecker(unittest.TestCase):
    """The checker itself rejects the forms the org policy forbids."""

    def test_bare_marker_is_rejected(self):
        self.assertTrue(marker_violations("x = 1  # %s\n" % KEYWORD))

    def test_prose_mention_is_rejected(self):
        self.assertTrue(marker_violations("# %s pythonsecurity:S2083 - safe\nx = 1\n" % KEYWORD))

    def test_prefixed_rule_key_is_rejected(self):
        self.assertTrue(marker_violations("x = 1  # %s(python:S2083) safe\n" % KEYWORD))

    def test_missing_reason_is_rejected(self):
        self.assertTrue(marker_violations("x = 1  # %s(S2083)\n" % KEYWORD))

    def test_valid_marker_is_accepted(self):
        self.assertEqual(marker_violations("x = 1  # %s(S2083) validated path\n" % KEYWORD), [])

    def test_keyword_inside_string_is_ignored(self):
        self.assertEqual(marker_violations("x = '# %s'\n" % KEYWORD), [])


class TestRepositoryMarkers(unittest.TestCase):
    """Every marker in the shipped package and tests follows the policy."""

    def test_all_markers_name_rule_and_reason(self):
        violations = []
        for directory in SCANNED_DIRS:
            for path in sorted((REPO_ROOT / directory).rglob("*.py")):
                source = path.read_text(encoding="utf-8")
                rel = path.relative_to(REPO_ROOT).as_posix()
                violations.extend(marker_violations(source, rel))
        self.assertEqual(violations, [], "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
