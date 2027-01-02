"""Guards a patch must pass before it is applied or re-run (SPEC C5 and its risk row).

"Patch removes rules or dumps full history" (and AGENTS.md rule 8, never weaken a check) is
closed off by: a protected-path denylist that no allowlist can override (ledger, config,
pipeline code, tests, tasks and check scripts), an allowlist of editable files, insert-only
edits checked in order (old text kept verbatim, once), a token ceiling on what a patch may add,
and an append-only ledger. The re-run executes the patched files, so a patch may change prompt
text only: Markdown, or the string values of a Python module that holds nothing but strings. In
Python the text already there must still decode to the same characters.
"""

import ast
import io
import re
import tokenize
from collections.abc import Iterable, Mapping, Sequence
from itertools import accumulate
from os.path import commonprefix
from pathlib import PurePosixPath

from nemogate.repair.patch import Edit

MAX_ADDED_TOKENS = 400
CHARS_PER_TOKEN = 4  # the same deliberately rough ratio family as common/llm.py's estimate

# Folders whose files a patch may never touch: the pipeline, tests, tasks, docs, CI.
_PROTECTED_DIRS = frozenset(
    {
        "schemas",
        "common",
        "ledger",
        "oracle",
        "gate",
        "proof",
        "repair",
        "report",
        "preflight",
        "tests",
        "tasks",
        "docs",
        ".github",
    }
)
# Ledgers (their regexes are predicates), configuration and lock files.
_PROTECTED_SUFFIXES = frozenset({".yaml", ".yml", ".toml", ".lock"})
# The only kinds of file a patch may change. Anything else may be run or installed.
_PROMPT_SUFFIXES = frozenset({".py", ".md"})


class GuardViolation(ValueError):
    """The patch breaks a repair guard and is rejected without being run."""


def protected_reason(path: str) -> str | None:
    """Why `path` can never be patched, or None if it may be."""
    parts = PurePosixPath(path.replace("\\", "/"))
    name = parts.name
    if name.startswith(".env"):
        return "secrets"
    if parts.suffix in _PROTECTED_SUFFIXES:
        return "a ledger, configuration or lock file"
    if any(part in _PROTECTED_DIRS for part in parts.parts[:-1]):
        return "pipeline, test, task, docs or CI folder"
    if parts.parts[:2] == ("src", "nemogate"):
        return "the package's own code"  # its modules and any folder not named above
    if name == "conftest.py" or name.startswith(("test_", "check_")) or name.endswith("_test.py"):
        return "a test or check script"
    if parts.suffix not in _PROMPT_SUFFIXES:
        return "not a prompt file (.py or .md)"
    return None


def check_editable(paths: Iterable[str]) -> None:
    for path in paths:
        reason = protected_reason(path)
        if reason is not None:
            raise GuardViolation(f"{path} is protected ({reason}) and can never be patched")


# A letter or digit, or the end of a sentence or clause: what a following word would run into.
_SENTENCE_END = frozenset(".!?:;,")


def _wordlike(char: str) -> bool:
    return char.isalnum() or char in _SENTENCE_END


# A run ending in a backslash, or in an escape the next characters could finish (\1 before a 2).
_UNFINISHED_ESCAPE = re.compile(
    r"(?<!\\)(?:\\\\)*\\(?:[0-7]{0,2}|\r|x[0-9a-fA-F]?|u[0-9a-fA-F]{0,3}"
    r"|U[0-9a-fA-F]{0,7}|N(?:\{[^}]*)?)\Z"
)
# Backslash-newlines at the start or end of a run. They are no line break at all.
_LEADING_BREAKS = re.compile(r"\A(?:\\\n)+")
_TRAILING_BREAKS = re.compile(r"(?<!\\)((?:\\\\)*)(?:\\\n)+\Z")


def _join_problem(left: str, inserted: str, right: str, python: bool) -> str | None:
    """Why `inserted`, placed between the characters `left` and `right` ("" at a file edge),
    would run into the text around it, or None.

    A backslash right before it is a string-literal line continuation or escape: it swallows even
    a leading newline, so the insert would be joined onto the line before ("the user.Copy ...").
    In Python, a backslash or unfinished escape ending it takes in what comes after the same way,
    and a backslash-newline at either end is no break. Markdown is not decoded. Otherwise a
    word must not touch a word or a sentence end without a space or newline between; quotes,
    brackets and other delimiters may touch it (inserting before a closing quote is fine).
    """
    if left == "\\":
        return "it comes right after a backslash, which would join it onto the line before"
    if python:
        if _UNFINISHED_ESCAPE.search(inserted):
            return (
                "it ends in an unfinished backslash escape, which would take in the text after it"
            )
        inserted = inserted.replace("\r\n", "\n").replace("\r", "\n")
        inserted = _TRAILING_BREAKS.sub(r"\1", _LEADING_BREAKS.sub("", inserted))
        if not inserted:
            return None
    return _word_join(left, inserted, right)


def _word_join(left: str, inserted: str, right: str) -> str | None:
    if _wordlike(left) and inserted[0].isalnum():
        return f"it starts right after {left!r} with no space or newline between"
    if _wordlike(inserted[-1]) and right.isalnum():
        return f"it ends right before {right!r} with no space or newline between"
    return None


def _check_joins(edit: Edit, text: str) -> None:
    """The text an insert-only edit adds must read as separate words in the patched file: the
    first live repair round glued its line on ("...for the user.Copy every rule...")."""
    python = PurePosixPath(edit.file.replace("\\", "/")).suffix == ".py"
    at = text.index(edit.old_string)
    cut = edit.new_string.index(edit.old_string)
    before, after = edit.new_string[:cut], edit.new_string[cut + len(edit.old_string) :]
    end = at + len(edit.old_string)
    joins = (
        (text[at - 1 : at], before, edit.old_string[:1]),
        (edit.old_string[-1:], after, text[end : end + 1]),
    )
    for left, inserted, right in joins:
        problem = inserted and _join_problem(left, inserted, right, python)
        if problem:
            raise GuardViolation(
                f"the text added in {edit.file} would run into its neighbour: {problem}. Start "
                f"the addition with a newline (or end it with one), and do not insert right after "
                f"a backslash ({inserted[:60]!r})"
            )


def _is_text(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


# One prompt string: what it decodes to, and the prefix of each quoted fragment it is written as.
_Prompt = tuple[str, list[str]]


def _prefixes(literal: bytes) -> list[str]:
    tokens = tokenize.tokenize(io.BytesIO(b"(" + literal + b")").readline)
    return [t.string[: t.string.index(t.string[-1])] for t in tokens if t.type == tokenize.STRING]


def _read_module(path: str, source: str) -> tuple[list[bytes], list[_Prompt]]:
    """The prompt strings of `source`, and what a patch must leave byte for byte: `source` with
    those literals cut out, then its comments, so that no comment can be added to drop a part of
    a prompt.

    A prompt module is an optional docstring and `NAME = "text"` statements, nothing else, so no
    code sits next to the strings to use them. It is read the way an import reads it: as bytes,
    so a coding comment cannot make comment text into code, and with a lone carriage return
    ending a line, so nothing hides behind one.
    """
    try:
        data = source.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
        encoding = tokenize.detect_encoding(io.BytesIO(data).readline)[0]
        body = ast.parse(data).body
        tokens = list(tokenize.tokenize(io.BytesIO(data).readline))
    except (SyntaxError, ValueError, tokenize.TokenError) as exc:
        raise GuardViolation(
            f"{path} is not valid Python with this patch ({exc}); add text only inside the "
            "quotes of a prompt string"
        ) from None
    if encoding != "utf-8":
        raise GuardViolation(f"{path} must stay plain UTF-8, not {encoding}")
    starts = [0, *accumulate(map(len, data.splitlines(keepends=True)))]
    pieces, prompts, kept_from = [], [], 0
    for index, node in enumerate(body):
        if index == 0 and isinstance(node, ast.Expr) and _is_text(node.value):
            continue  # the docstring stays as it is
        if not (
            isinstance(node, ast.Assign)
            and all(isinstance(target, ast.Name) for target in node.targets)
            and _is_text(node.value)
        ):
            raise GuardViolation(
                f"{path} line {node.lineno} is not a prompt string: only a module made of "
                'NAME = "text" statements can be patched'
            )
        value = node.value
        start = starts[value.lineno - 1] + value.col_offset
        pieces.append(data[kept_from:start])
        kept_from = starts[value.end_lineno - 1] + value.end_col_offset
        prompts.append((value.value, _prefixes(data[start:kept_from])))
    pieces.append(data[kept_from:])
    pieces += [token.string.encode() for token in tokens if token.type == tokenize.COMMENT]
    return pieces, prompts


def check_prompt_modules(files: Mapping[str, str]) -> None:
    """Refuse a Python file no patch could ever change, before a model is paid to try."""
    for path, source in files.items():
        if PurePosixPath(path.replace("\\", "/")).suffix == ".py":
            _read_module(path, source)


def _nul_or_surrogates(text: str) -> int:
    return sum(char == "\0" or "\ud800" <= char <= "\udfff" for char in text)


# A character no prompt is written with, to find where a source position lands in a value.
_MARK = "\ue000"


def _marked_values(path: str, source: str, at: int) -> list[str] | None:
    """The prompt values of `source` with a mark added where source position `at` is read, or
    None if that position is neither inside a string's quotes nor between two quoted pieces (the
    last mark starts a new line, to get out of a comment)."""
    for mark in (_MARK, f' "{_MARK}" ', f'\n"{_MARK}" '):
        try:
            prompts = _read_module(path, source[:at] + mark + source[at:])[1]
        except GuardViolation:
            continue
        values = [value for value, _ in prompts]
        if any(_MARK in value for value in values):
            return values
    return None


def _added_run(old: str, new: str, at: int) -> str | None:
    """The text `new` adds to `old` at index `at`, or None if anything else changed too."""
    run = new[at : at + len(new) - len(old)]
    return run if new == old[:at] + run + old[at:] else None


def _check_insertion(path: str, before: str, at: int, run: str) -> None:
    """Source text `run` is inserted into `before` at `at`. In each prompt string it may only add
    text where it was put: an inserted backslash, quote or prefix can change how the text that
    was already there is read, and words can meet where the source seems to keep them apart."""
    kept, old_prompts = _read_module(path, before)
    kept_after, new_prompts = _read_module(path, before[:at] + run + before[at:])
    if kept != kept_after:
        raise GuardViolation(
            f"the patch changes {path} outside its prompt strings; add text only inside the "
            "quotes of a prompt string"
        )
    if not run:
        return
    reread = GuardViolation(
        f"the patch changes how text already in {path} is read; do not add a backslash in front "
        "of a word, or quotes that split a string"
    )
    marked = _marked_values(path, before, at)
    if marked is None:
        raise reread
    # the same bytes outside the strings means the same number of strings
    for (old, old_prefixes), (new, new_prefixes), mark in zip(
        old_prompts, new_prompts, marked, strict=True
    ):
        if old_prefixes != new_prefixes and any(old_prefixes + new_prefixes):
            raise GuardViolation(
                f"the patch changes a string prefix in {path}, or adds a quoted piece beside a "
                "prefixed string; add the text inside the quotes already there"
            )
        if mark == old:  # the run is not in this string
            if new != old:
                raise reread
            continue
        spot = len(commonprefix([old, mark]))
        added = _added_run(old, new, spot)
        if mark != old[:spot] + _MARK + old[spot:] or added is None:
            raise reread
        if _nul_or_surrogates(added):
            raise GuardViolation(f"the patch adds a NUL or surrogate character to {path}")
        if added and _word_join(old[max(spot - 1, 0) : spot], added, old[spot : spot + 1]):
            raise GuardViolation(
                f"the added text would run into a word already in a prompt string in {path}; "
                "put a space or a newline between them"
            )


def check_edits(edits: Sequence[Edit], files: Mapping[str, str]) -> None:
    """Each edit is checked against the text as left by the edits before it, which is exactly
    how apply_edits applies them, so overlapping edits cannot slip through."""
    # First, so that no message below (and no report) carries a character that cannot be written.
    try:
        "".join(edit.file + edit.old_string + edit.new_string for edit in edits).encode("utf-8")
    except UnicodeEncodeError:
        raise GuardViolation("an edit holds a character that is not valid text") from None
    if any("\0" in edit.new_string for edit in edits):
        raise GuardViolation("an edit holds a NUL character")
    current = dict(files)
    added = 0
    insertions: list[tuple[str, str, int, str]] = []  # (path, text before, position, run)
    for edit in edits:
        if edit.file not in files:
            raise GuardViolation(f"{edit.file} is not one of the editable files")
        check_editable([edit.file])
        text = current[edit.file]
        found = text.count(edit.old_string) if edit.old_string else 0
        if found != 1:
            raise GuardViolation(
                f"old_string must occur exactly once in {edit.file} (it occurs {found} times: "
                f"{edit.old_string[:80]!r})"
            )
        if edit.old_string not in edit.new_string:
            raise GuardViolation(
                f"edits must be insert-only: new_string must keep old_string verbatim ({edit.file})"
            )
        _check_joins(edit, text)
        # The text added in front of old_string and behind it, applied one after the other.
        cut = edit.new_string.index(edit.old_string)
        front, back = edit.new_string[:cut], edit.new_string[cut + len(edit.old_string) :]
        at = text.index(edit.old_string)
        fronted = text[:at] + front + text[at:]
        end = at + len(front) + len(edit.old_string)
        current[edit.file] = fronted[:end] + back + fronted[end:]
        insertions += [(edit.file, text, at, front), (edit.file, fronted, end, back)]
        added += len(edit.new_string) - len(edit.old_string)
    if added > MAX_ADDED_TOKENS * CHARS_PER_TOKEN:
        raise GuardViolation(
            f"the patch adds about {added // CHARS_PER_TOKEN} tokens, over the token ceiling of "
            f"{MAX_ADDED_TOKENS}"
        )
    for path, before, position, run in insertions:
        if PurePosixPath(path.replace("\\", "/")).suffix == ".py":
            _check_insertion(path, before, position, run)


def check_append_only(before: str, after: str) -> None:
    if not after.startswith(before):
        raise GuardViolation("the ledger is append-only to the repair agent")
