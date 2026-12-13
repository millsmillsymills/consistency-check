"""Source-file discovery shared by rule modules.

Pure and side-effect-free: every function reads repo files and returns data.
"""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from consistency_check.types import Repo


def python_sources(repo: Repo) -> list[Path]:
    """Every .py file under the repo's src/ directory."""
    src = repo.path / "src"
    return list(src.rglob("*.py")) if src.is_dir() else []


_GO_EXCLUDED_DIRS = frozenset({"vendor", "third_party", "testdata", "node_modules"})
_GO_TOKEN_RE = re.compile(
    r'[A-Za-z_]\w*|"(?:\\[^\n]|[^"\\\n])*"|`[^`]*`|[().;]',
    re.DOTALL,
)


def _is_excluded_go_path(repo: Repo, path: Path) -> bool:
    """Whether a repository-relative path crosses the default Go exclusion boundary."""
    return any(
        part.startswith(".") or part in _GO_EXCLUDED_DIRS
        for part in path.relative_to(repo.path).parts
    )


def _go_files(repo: Repo) -> list[Path]:
    """Every directly owned Go file, with one exclusion policy for production and tests.

    Skips dot-prefix dirs (.git, .worktrees, .venv, etc.) so stale copies
    under git worktrees or vendor caches don't poison the heuristics, and skips
    vendored/third-party trees so a dependency's source is not graded as if the
    repo had written it.

    Exclusions are tested against the repo-relative path only. Matching against
    ``p.parts`` would test every ancestor too, so a checkout that merely *sits*
    under a directory named ``vendor`` or ``.worktrees`` would yield no sources
    at all and pass every Go rule on an empty list.
    """
    return sorted(
        p
        for p in repo.path.rglob("*.go")
        if p.is_file() and not _is_excluded_go_path(repo, p)
    )


def _go_string_value(token: str) -> str | None:
    """Return one Go string token's value, including escaped import paths."""
    if token.startswith("`") and token.endswith("`"):
        return token[1:-1].replace("\r", "")
    if not token.startswith('"'):
        return None
    try:
        value = ast.literal_eval(token)
    except (SyntaxError, ValueError):
        return None
    return value if isinstance(value, str) else None


def _go_import_paths(text: str) -> set[str]:
    """Extract import paths without treating comments or other literals as imports."""
    tokens = _GO_TOKEN_RE.findall(strip_go_comments(text))
    imports: set[str] = set()
    index = 0
    while index < len(tokens):
        if tokens[index] != "import":
            index += 1
            continue
        index += 1
        if index < len(tokens) and tokens[index] == "(":
            index += 1
            while index < len(tokens) and tokens[index] != ")":
                if (path := _go_string_value(tokens[index])) is not None:
                    imports.add(path)
                index += 1
            index += 1
            continue
        for token in tokens[index : index + 2]:
            if (path := _go_string_value(token)) is not None:
                imports.add(path)
                break
        index += 1
    return imports


def _go_mod_word(text: str) -> str | None:
    """Read the first go.mod word, including its quoted form."""
    text = text.lstrip()
    if not text:
        return None
    if text[0] in {'"', "`"}:
        match = _GO_TOKEN_RE.match(text)
        return _go_string_value(match.group()) if match is not None else None
    return text.split(maxsplit=1)[0]


def _go_mod_files(repo: Repo) -> list[Path]:
    """Repository-contained module files available as local import aliases."""
    root = repo.path.resolve()
    return sorted(
        p
        for p in repo.path.rglob("go.mod")
        if p.is_file() and p.parent.resolve().is_relative_to(root)
    )


def _go_workspace_files(repo: Repo) -> list[Path]:
    """Repository-contained workspace files that can define local replacements."""
    root = repo.path.resolve()
    return sorted(
        p
        for p in repo.path.rglob("go.work")
        if p.is_file() and p.parent.resolve().is_relative_to(root)
    )


def _go_module_roots(repo: Repo, go_mods: list[Path]) -> list[tuple[str, Path]]:
    """Map directly owned module names to repository-contained directories."""
    root = repo.path.resolve()
    modules: list[tuple[str, Path]] = []
    for go_mod in go_mods:
        text = go_mod.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^\s*module\s+(.+)$", text, re.MULTILINE)
        directory = go_mod.parent.resolve()
        if (
            match is not None
            and directory.is_relative_to(root)
            and (module := _go_mod_word(match.group(1))) is not None
        ):
            modules.append((module, directory))
    return sorted(modules, key=lambda item: len(item[0]), reverse=True)


def _replace_specs(text: str) -> list[tuple[str, str]]:
    """Return old-module and target words from single or block replace directives."""
    specs: list[tuple[str, str]] = []
    in_block = False
    for raw_line in strip_go_comments(text).splitlines():
        line = raw_line.strip()
        if line in {"replace (", "replace("}:
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        if line.startswith("replace "):
            line = line.removeprefix("replace ").strip()
        elif not in_block:
            continue
        if "=>" not in line:
            continue
        left, right = line.split("=>", maxsplit=1)
        old = _go_mod_word(left)
        target = _go_mod_word(right)
        if old is not None and target is not None:
            specs.append((old, target))
    return specs


def _go_local_replacements(repo: Repo, configs: list[Path]) -> list[tuple[str, Path]]:
    """Map local replace aliases to targets contained by the audited repository."""
    root = repo.path.resolve()
    replacements: list[tuple[str, Path]] = []
    for config in configs:
        text = config.read_text(encoding="utf-8", errors="replace")
        for module, target in _replace_specs(text):
            if not target.startswith((".", "/")):
                continue
            directory = (config.parent / target).resolve()
            if directory.is_relative_to(root):
                replacements.append((module, directory))
    return sorted(replacements, key=lambda item: len(item[0]), reverse=True)


def _module_package_dir(import_path: str, modules: list[tuple[str, Path]]) -> Path | None:
    """Resolve an import against the longest matching module-name prefix."""
    for module, root in modules:
        if import_path == module:
            return root
        if import_path.startswith(f"{module}/"):
            return root.joinpath(*import_path.removeprefix(f"{module}/").split("/"))
    return None


def _vendor_package_dir(
    repo: Repo,
    source: Path,
    import_path: str,
    modules: list[tuple[str, Path]],
) -> Path | None:
    """Resolve an imported vendored package from the source's nearest module root."""
    source = source.resolve()
    roots = [root for _, root in modules if source.is_relative_to(root)]
    root = max(roots, key=lambda path: len(path.parts), default=repo.path.resolve())
    return root.joinpath("vendor", *import_path.split("/"))


def _local_package_dir(
    repo: Repo,
    source: Path,
    import_path: str,
    modules: list[tuple[str, Path]],
    replacements: list[tuple[str, Path]],
) -> Path | None:
    """Resolve a repository-contained package through a module name or local alias."""
    replaced = _module_package_dir(import_path, replacements)
    module = _module_package_dir(import_path, modules)
    vendor = _vendor_package_dir(repo, source, import_path, modules)
    root = repo.path.resolve()
    for candidate in (replaced, module, vendor):
        if candidate is None:
            continue
        directory = candidate.resolve()
        if directory.is_relative_to(root) and directory.is_dir():
            return directory
    return None


def _package_go_files(directory: Path) -> list[Path]:
    """Production Go files compiled as part of one resolved local package."""
    return sorted(
        p
        for p in directory.glob("*.go")
        if p.is_file() and not p.name.startswith(".") and not p.name.endswith("_test.go")
    )


def _reachable_go_files(repo: Repo, seeds: list[Path]) -> list[Path]:
    """Expand directly owned sources through recursively reachable local imports."""
    go_mods = _go_mod_files(repo)
    modules = _go_module_roots(repo, go_mods)
    replacements = _go_local_replacements(repo, [*go_mods, *_go_workspace_files(repo)])
    found = set(seeds)
    pending = list(seeds)
    while pending:
        source = pending.pop()
        text = source.read_text(encoding="utf-8", errors="replace")
        for import_path in _go_import_paths(text):
            directory = _local_package_dir(repo, source, import_path, modules, replacements)
            if directory is None or not directory.is_dir():
                continue
            for imported in _package_go_files(directory):
                if imported not in found:
                    found.add(imported)
                    pending.append(imported)
    return sorted(found)


def go_sources(repo: Repo) -> list[Path]:
    """Owned production Go files, excluding tests and dependency/fixture trees."""
    return [p for p in _go_files(repo) if not p.name.endswith("_test.go")]


def go_compiled_sources(repo: Repo) -> list[Path]:
    """Production sources plus imported packages otherwise hidden by exclusions."""
    return _reachable_go_files(repo, go_sources(repo))


def go_test_sources(repo: Repo) -> list[Path]:
    """Owned Go test files, with the same exclusions as production discovery."""
    return [p for p in _go_files(repo) if p.name.endswith("_test.go")]


def combined_source_text(repo: Repo) -> str:
    """Concatenated text of the repo's language-appropriate source files."""
    sources = python_sources(repo) if repo.language == "python" else go_sources(repo)
    return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in sources)


def _consume_quoted(text: str, i: int) -> int:
    """Index just past the string literal opening at ``i``.

    Only a backtick raw string may span lines. Ending the others at the newline
    keeps one unbalanced quote from consuming the rest of the file.

    An opener with no closer yields the index just past the opener itself, not
    the end of the text: see ``_unclosed`` for why swallowing the remainder is
    the one outcome a scanner feeding an auditor must not have.
    """
    quote = text[i]
    start = i
    i += 1
    while i < len(text):
        if text[i] == "\n" and quote != "`":
            return i
        if text[i] == "\\" and quote != "`":
            # An escape must not step over the newline that ends the literal, or
            # the scan runs on into the next line and grades that line's string
            # contents as code.
            if text[i + 1 : i + 2] == "\n":
                return i + 1
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    return _unclosed(start, 1)


def _unclosed(start: int, delim_len: int) -> int:
    """Where to resume after a literal opener that is never closed.

    Consuming to end of input is what the language does, but it is the wrong
    thing for an auditor: everything after the opener is blanked, so the rules
    read a file with no stdout writes, no untimed clients and no retired error
    codes, and the repo passes. Treating the stray delimiter as an ordinary
    character instead keeps the rest of the file readable. The cost is that an
    unterminated literal's prose is graded as code, which can only produce a
    false failure — the direction an audit is allowed to be wrong in.
    """
    return start + delim_len


def mask_literal_contents(text: str) -> str:
    """Replace the interior of every string literal with underscores.

    Keeps the literal's shape — so a construction like ``Server("x")`` still
    reads as a call with an argument — while making the *contents* unreadable to
    the call-shaped patterns, which would otherwise match a constructor named
    inside an error message.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] in "\"'`":
            end = _consume_quoted(text, i)
            span = text[i:end]
            closed = len(span) >= 2 and span[-1] == span[0]
            body = span[1:-1] if closed else span[1:]
            out.append(span[0] + re.sub(r"[^\n]", "_", body) + (span[0] if closed else ""))
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def mask_literal_braces(text: str) -> str:
    """Blank brace characters inside string literals, keeping offsets stable.

    Balanced-brace scanning over text that deliberately keeps its literals would
    otherwise end a composite literal early at a ``}`` written inside a
    description string.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] in "\"'`":
            end = _consume_quoted(text, i)
            out.append(re.sub(r"[{}]", " ", text[i:end]))
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def strip_go_comments(text: str) -> str:
    """Remove Go ``//`` and ``/* */`` comments, keeping literals and line count intact.

    Quote-aware, and one pass over the whole text rather than one per line. A
    backtick raw string spans lines, so a per-line strip cannot tell that a
    ``//`` sits inside one; truncating the line that closes the string hands the
    literal scanner an unterminated raw string, which then consumes every
    remaining line. Both comment forms are recognised here so that neither can
    be opened from inside a literal nor a literal from inside a comment.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end == -1 else end
        elif text[i] in "\"'`":
            end = _consume_quoted(text, i)
            out.append(text[i:end])
            i = end
        elif text.startswith("/*", i):
            end = len(text) if (close := text.find("*/", i + 2)) == -1 else close + 2
            out.append("\n" * text.count("\n", i, end))
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _consume_python_quoted(text: str, i: int) -> int:
    r"""Index just past the Python string literal opening at ``i``.

    Only a triple-quoted string may span lines. Ending the others at the newline
    keeps one unbalanced quote from consuming the rest of the file. A backslash
    escapes the following character in raw strings too — ``r"\"`` is not a
    terminated literal — so the escape branch is unconditional.
    """
    delim = text[i] * 3 if text.startswith(text[i] * 3, i) else text[i]
    start = i
    i += len(delim)
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == "\n" and len(delim) == 1:
            return i
        if text.startswith(delim, i):
            return i + len(delim)
        i += 1
    return _unclosed(start, len(delim))


def strip_python_comments(text: str) -> str:
    """Remove ``#`` comments in one quote-aware pass, keeping literals intact.

    One pass over the whole text rather than one per line, for the reason
    ``strip_go_comments`` gives: a triple-quoted string spans lines, so a
    per-line strip cannot tell that a ``#`` sits inside one. Truncating the line
    that closes the string orphans the opening quotes, which then pair with the
    next triple-quoted string in the file and delete everything between.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "#":
            end = text.find("\n", i)
            i = len(text) if end == -1 else end
        elif text[i] in "\"'":
            end = _consume_python_quoted(text, i)
            out.append(text[i:end])
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def strip_python_literals(text: str) -> str:
    """Drop every Python string literal, keeping the line count."""
    return _drop_python_literals(text, triple_only=False)


def strip_python_docstrings(text: str) -> str:
    """Drop triple-quoted strings only, keeping other literals and the line count.

    For callers that need the value inside a literal — a ``transport="http"``
    argument — but not the prose inside a docstring.
    """
    return _drop_python_literals(text, triple_only=True)


def _drop_python_literals(text: str, *, triple_only: bool) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] in "\"'":
            end = _consume_python_quoted(text, i)
            span = text[i:end]
            keep = triple_only and not span.startswith(('"""', "'''"))
            out.append(span if keep else "\n" * text.count("\n", i, end))
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def strip_go_literals(text: str) -> str:
    """Drop every Go string, rune, and raw-string body, keeping the line count.

    Go has three quote forms and a scanner that knows only two misreads both
    ways: a backtick raw string's contents are graded as code, and an apostrophe
    inside one opens a rune span that deletes every line up to the next
    apostrophe. Only a raw string may span lines; the other two end at the
    newline they cannot cross.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] in "\"'`":
            end = _consume_quoted(text, i)
            out.append("\n" * text.count("\n", i, end))
            i = end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def code_only(text: str, line_comment: str) -> str:
    """Strip comments then string literals, so prose cannot register as code.

    Every comment goes first because the literal scan is comment-blind: an
    apostrophe or a lone ``"`` written in a comment pairs with the next quote in
    real code, and the span between them — up to the whole rest of the file — is
    deleted before any check reads it. An empty file passes everything.
    """
    if line_comment == "//":
        return strip_go_literals(strip_go_comments(text))
    return strip_python_literals(strip_python_comments(text))


def code_and_literals(text: str, line_comment: str) -> str:
    """Strip docstrings and comments but keep string literals.

    ``code_only`` drops literals too, which is right for call-shaped heuristics
    but wrong when the value being detected *is* a literal, e.g. a
    ``transport="streamable-http"`` argument. Go has no docstring form, so its
    path stops at comments.
    """
    if line_comment == "//":
        return strip_go_comments(text)
    return strip_python_docstrings(strip_python_comments(text))


def _combined(repo: Repo, scrub: Callable[[str, str], str]) -> str:
    """Join the repo's sources, scrubbing each file before the join.

    A span deleted from the concatenation could otherwise start in one file and
    end in another, erasing every file between them.
    """
    marker = "#" if repo.language == "python" else "//"
    sources = python_sources(repo) if repo.language == "python" else go_sources(repo)
    return "\n".join(
        scrub(p.read_text(encoding="utf-8", errors="replace"), marker) for p in sources
    )


def combined_code_only_text(repo: Repo) -> str:
    """``combined_code_text`` with string literals dropped too.

    For checks whose subject is a value written in code, not in a literal: a
    migration note ("do not use -32002") names the thing it forbids, and reading
    it as the thing itself inverts the rule.
    """
    return _combined(repo, code_only)


def combined_code_text(repo: Repo) -> str:
    """``combined_source_text`` with docstrings and comments removed, literals kept."""
    return _combined(repo, code_and_literals)
