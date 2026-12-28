"""A check that cannot fail proves nothing.

Five assertions in the isolation tests were always true by construction
(`... or True`, dead `if False` branches, `... or r.status_code` right after a
status assertion). This guard keeps that construct out of the suite.
"""
from __future__ import annotations

import re
from pathlib import Path

VACUOUS_PATTERNS = (
    re.compile(r"\bor True\b"),
    re.compile(r"\bif False\b"),
    re.compile(r"\bor r\.status_code\b"),
)


def test_no_vacuous_assertions_in_tests():
    tests_dir = Path(__file__).parent
    offenders = [
        f"{path.name}:{n}: {line.strip()}"
        for path in sorted(tests_dir.glob("test_*.py"))
        if path.name != Path(__file__).name
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if any(rx.search(line) for rx in VACUOUS_PATTERNS)
    ]
    assert offenders == [], "\n".join(offenders)
