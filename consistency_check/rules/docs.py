"""Rules: documentation (MCP-003, 004, 007, 008, 009, 010, 027)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

from consistency_check._git import TrackedFilesLimitError, tracked_files
from consistency_check.types import Rule, Stage, Tier

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from typing import BinaryIO

    from consistency_check.types import Repo

_README_GROUPS = (
    {"status"},
    {"quick start", "install"},
    {"configuration", "environment variables"},
    {"development"},
    {"license"},
)
_CLIENT_NAMES = ("Claude Desktop", "Cursor", "Continue.dev", "Claude Code")
_STANDARDS_LINK = "consistency-check/docs/standards"

_PROSE_ROOT_FILES = ("README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md")
_BANNED_PHRASES_NAME = "consistency_check/data/banned-phrases.txt"
_BANNED_PHRASES = resources.files("consistency_check") / "data" / "banned-phrases.txt"
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_MAX_PROSE_HITS = 5
_MAX_PROSE_FILES = 128
_MAX_PROSE_DEPTH = 8
_MAX_PROSE_PATH_BYTES = 256 * 1024
_MAX_PROSE_FILE_BYTES = 1024 * 1024
_MAX_PROSE_TOTAL_BYTES = 4 * 1024 * 1024
_PROSE_PATHSPECS = (*_PROSE_ROOT_FILES, ":(glob)docs/**/*.md")


class _ProseLimitError(RuntimeError):
    """The audited prose exceeds a resource limit."""


@dataclass(slots=True)
class _ProseBudget:
    total_bytes: int = 0


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def _h2s(text: str) -> set[str]:
    return {m.group(1).strip().lower() for m in re.finditer(r"(?m)^##\s+(.+?)\s*$", text)}


def _check_changelog(repo: Repo) -> str | None:
    cl = repo.path / "CHANGELOG.md"
    if not cl.is_file():
        return "CHANGELOG.md missing"
    text = _read(cl)
    if not re.search(r"(?m)^##\s+\[(Unreleased|\d+\.\d+\.\d+)\]", text):
        return "CHANGELOG.md does not use Keep-a-Changelog headings"
    return None


def _check_contributing(repo: Repo) -> str | None:
    return None if (repo.path / "CONTRIBUTING.md").is_file() else "CONTRIBUTING.md missing"


def _check_readme_sections(repo: Repo) -> str | None:
    text = _read(repo.path / "README.md").lower()
    if not text:
        return "README.md missing"
    found = _h2s(text)
    missing_groups = [g for g in _README_GROUPS if not (g & found)]
    if missing_groups:
        return f"README missing required sections: {[sorted(g) for g in missing_groups]}"
    return None


def _check_readme_clients(repo: Repo) -> str | None:
    text = _read(repo.path / "README.md")
    if any(name in text for name in _CLIENT_NAMES):
        return None
    return (
        "README does not declare any MCP client setup"
        " (Claude Desktop, Cursor, Continue.dev, Claude Code)"
    )


def _check_claude_md_link(repo: Repo) -> str | None:
    text = _read(repo.path / "CLAUDE.md")
    if _STANDARDS_LINK in text:
        return None
    return f"CLAUDE.md does not reference {_STANDARDS_LINK}"


def _check_docs_dir(repo: Repo) -> str | None:
    docs = repo.path / "docs"
    if not docs.is_dir():
        return "docs/ directory missing"
    if not any(docs.rglob("*.md")):
        return "docs/ contains no markdown"
    return None


def _banned_phrase_patterns() -> list[tuple[str, re.Pattern[str]]]:
    try:
        raw = _BANNED_PHRASES.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"cannot read the banned-phrase list at {_BANNED_PHRASES_NAME}: {exc}"
        raise RuntimeError(msg) from exc
    patterns = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            patterns.append((line, re.compile(line, re.IGNORECASE)))
        except re.error as exc:
            msg = f"invalid pattern in {_BANNED_PHRASES_NAME}: {line!r}: {exc}"
            raise RuntimeError(msg) from exc
    return patterns


def _prose_surfaces(repo: Repo) -> list[str]:
    root_files = [name for name in _PROSE_ROOT_FILES if (repo.path / name).is_file()]
    try:
        tracked = tracked_files(
            repo.path,
            pathspecs=_PROSE_PATHSPECS,
            max_output_bytes=_MAX_PROSE_PATH_BYTES,
        )
    except TrackedFilesLimitError as exc:
        msg = f"tracked prose paths exceed {_MAX_PROSE_PATH_BYTES}-byte discovery limit"
        raise _ProseLimitError(msg) from exc

    # Without git, scanning a discovered docs path could publish the name and
    # contents of an untracked local draft. Root files are a fixed public list.
    if tracked is None:
        return sorted(root_files)

    found: list[str] = []
    for rel in tracked:
        path = repo.path / rel
        if not path.is_file():
            continue
        if rel.startswith("docs/"):
            depth = len(path.relative_to(repo.path / "docs").parts) - 1
            if depth > _MAX_PROSE_DEPTH:
                msg = f"tracked prose exceeds {_MAX_PROSE_DEPTH}-directory depth limit"
                raise _ProseLimitError(msg)
        found.append(rel)
        if len(found) > _MAX_PROSE_FILES:
            msg = f"prose surfaces exceed {_MAX_PROSE_FILES}-file limit"
            raise _ProseLimitError(msg)
    return sorted(found)


def _decoded_lines(source: BinaryIO, budget: _ProseBudget) -> list[str]:
    """Read one bounded binary line and preserve ``str.splitlines`` semantics."""
    file_remaining = _MAX_PROSE_FILE_BYTES - source.tell()
    total_remaining = _MAX_PROSE_TOTAL_BYTES - budget.total_bytes
    allowed = min(file_remaining, total_remaining)
    raw = source.readline(allowed + 1)
    if len(raw) > allowed:
        if file_remaining <= total_remaining:
            msg = f"prose file exceeds {_MAX_PROSE_FILE_BYTES}-byte limit"
        else:
            msg = f"prose surfaces exceed {_MAX_PROSE_TOTAL_BYTES}-byte aggregate limit"
        raise _ProseLimitError(msg)
    budget.total_bytes += len(raw)
    return raw.decode("utf-8", errors="replace").splitlines()


def _prose_lines(path: Path, budget: _ProseBudget) -> Iterator[str]:
    """Stream prose lines while blanking fenced code and enforcing byte budgets.

    A README's usage examples are code, not prose; ``our tool`` inside a shell
    snippet is a command, not a marketing cliche.
    """
    fenced = False
    with path.open("rb") as source:
        while lines := _decoded_lines(source, budget):
            for line in lines:
                if _FENCE.match(line):
                    fenced = not fenced
                    yield ""
                else:
                    yield "" if fenced else line


def _check_writing_voice(repo: Repo) -> str | None:
    patterns = _banned_phrase_patterns()
    hits: list[str] = []
    hit_count = 0
    budget = _ProseBudget()
    try:
        for rel in _prose_surfaces(repo):
            for lineno, line in enumerate(_prose_lines(repo.path / rel, budget), start=1):
                for raw, pattern in patterns:
                    if match := pattern.search(line):
                        hit_count += 1
                        if len(hits) < _MAX_PROSE_HITS:
                            hits.append(f"{rel}:{lineno} {match.group(0)!r} (banned: {raw})")
    except _ProseLimitError as exc:
        return f"writing-voice scan limit exceeded: {exc}"
    if not hit_count:
        return None
    tail = f" and {hit_count - _MAX_PROSE_HITS} more" if hit_count > _MAX_PROSE_HITS else ""
    return f"banned writing-voice phrases: {'; '.join(hits)}{tail}"


RULES: tuple[Rule, ...] = (
    Rule(
        id="MCP-003",
        tier=Tier.SHOULD,
        statement="CHANGELOG.md present, Keep-a-Changelog format",
        check=_check_changelog,
    ),
    Rule(
        id="MCP-004",
        tier=Tier.SHOULD,
        statement="CONTRIBUTING.md present",
        check=_check_contributing,
    ),
    Rule(
        id="MCP-007",
        tier=Tier.MUST,
        statement="README has required sections",
        check=_check_readme_sections,
        min_stage=Stage.S0,
    ),
    Rule(
        id="MCP-008",
        tier=Tier.SHOULD,
        statement="README declares MCP client setup",
        check=_check_readme_clients,
    ),
    Rule(
        id="MCP-009",
        tier=Tier.MUST,
        statement="CLAUDE.md references canonical standards",
        check=_check_claude_md_link,
        min_stage=Stage.S0,
    ),
    Rule(
        id="MCP-010",
        tier=Tier.SHOULD,
        statement="docs/ exists with markdown content",
        check=_check_docs_dir,
        min_stage=Stage.S0,
    ),
    Rule(
        id="MCP-027",
        tier=Tier.MUST,
        statement="Prose surfaces are free of writing-voice banned phrases",
        check=_check_writing_voice,
    ),
)
