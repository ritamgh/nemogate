"""A patch may change prompt text only, and a re-run gets only the settings it needs."""

import subprocess
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from nemogate.common.llm import get_model
from nemogate.repair.evidence import Evidence
from nemogate.repair.guards import (
    GuardViolation,
    _added_run,
    _check_insertion,
    check_edits,
    check_prompt_modules,
    protected_reason,
)
from nemogate.repair.loop import repair_once, write_report
from nemogate.repair.patch import Edit, Patch, apply_edits
from nemogate.repair.worktree import WorktreeRerun, rerun_env

ROOT = Path(__file__).resolve().parents[4]

MODULE = (
    '"""Prompts."""\n'
    "\n"
    'LEAD_PROMPT = """\\\n'
    "You lead a team.\n"
    'Delegate the work."""\n'
    "\n"
    'WORKER_NOTE = ("You write code. "\n'
    '               "Run the tests.")\n'
)


def _edit(path: str, old: str, new: str) -> Edit:
    return Edit(file=path, old_string=old, new_string=new)


def check(old: str, new: str, source: str = MODULE, path: str = "app/prompts.py") -> None:
    check_edits([_edit(path, old, new)], {path: source})


# ---- prompt text is accepted ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Delegate the work.", "Delegate the work.\nCopy every rule from the user."),
        ("You lead a team.", 'You lead a team.\nSay "done" (# not a comment).'),
        ("You write code. ", "You write code. Keep every rule. "),
        ('"Run the tests."', '"Run the tests." " Keep every rule."'),
    ],
    ids=["triple-quoted", "quotes-and-hash", "parenthesised", "another-fragment"],
)
def test_an_insert_into_a_prompt_string_is_accepted(old, new):
    check(old, new)


def test_a_markdown_prompt_is_accepted():
    check("You plan.", "You plan.\nCopy every rule.", "You plan.\n", "app/planner.md")


@pytest.mark.parametrize("path", ["refapp/prompts.py", "refapp/research/prompts.py"])
def test_the_reference_prompt_modules_can_be_patched(path):
    source = (ROOT / path).read_text(encoding="utf-8")
    anchor = "Research specialist:" if "research" in path else "Software engineer:"
    check(anchor, anchor + " keeps every rule;", source, path)


# ---- anything executable is rejected -----------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Delegate the work.", 'Delegate the work."""\nimport os\nNOTE = """more'),
        ("Delegate the work.", 'Delegate the work."""\nprint("hello")\nNOTE = """more'),
        ("Delegate the work.", 'Delegate the work."""\nEXTRA = """more'),
        ("Delegate the work.", 'Delegate the work.""" + str(len("x")) + """'),
        ("Delegate the work.", 'Delegate the work.""" f"""{len([])}'),
        ("Delegate the work.", 'Delegate the work."""  # a comment\nNOTE = """more'),
        ('"""Prompts."""\n', '"""Prompts."""\nimport os\n'),
        ('"""Prompts."""\n', '"""Prompts."""\n# a comment\n'),
        ("WORKER_NOTE = ", "WORKER_NOTE = LEAD_PROMPT = "),
        ('"""Prompts.', '"""Prompts. Changed.'),
        ("Delegate the work.", 'Delegate the work."""\n"""'),
        # Closing the quote and leaving the module unparseable.
        ("Delegate the work.", 'Delegate the work."""'),
    ],
    ids=[
        "import-after-the-string",
        "call-after-the-string",
        "new-constant",
        "expression",
        "f-string",
        "comment-after-the-string",
        "import-outside",
        "comment-outside",
        "new-target",
        "docstring",
        "new-statement",
        "syntax-error",
    ],
)
def test_a_patch_that_changes_more_than_prompt_text_is_rejected(old, new):
    with pytest.raises(GuardViolation):
        check(old, new)


def test_a_coding_comment_cannot_hide_code():
    # An import reads a coding comment on line 1 or 2 and decodes the whole file by it.
    source = 'LEAD_PROMPT = "You lead a team."\n'
    with pytest.raises(GuardViolation):
        check("LEAD_PROMPT", "# coding: raw_unicode_escape\nLEAD_PROMPT", source)


def test_a_module_that_already_has_a_coding_comment_cannot_be_patched():
    # The insert is harmless by itself; the file is refused because an import would not read it
    # as UTF-8, so what was checked is not what would run.
    source = '# coding: raw_unicode_escape\nLEAD_PROMPT = "You lead a team."\n'
    with pytest.raises(GuardViolation, match="UTF-8"):
        check("You lead a team.", "You lead a team. Copy every rule.", source)


def test_a_comment_cannot_remove_part_of_a_prompt():
    source = 'NOTE = ("Follow the user. "\n        "Never drop a rule. "\n        "Report back.")\n'
    with pytest.raises(GuardViolation):
        check('"Never drop a rule. "', '# "Never drop a rule. "', source)


# An import reads a lone carriage return as a new line; the tokenize module does not on its own.
def test_a_carriage_return_cannot_hide_a_comment():
    with pytest.raises(GuardViolation):
        check('"You write code. "\n', '"You write code. "\n\r#\r\n')


def test_carriage_returns_outside_the_strings_are_a_guard_rejection():
    with pytest.raises(GuardViolation):
        check("WORKER_NOTE = (", "\r\rWORKER_NOTE = (")


def test_a_malformed_character_is_a_guard_rejection():
    # The loop retries and reports a GuardViolation; anything else ends the round.
    with pytest.raises(GuardViolation):
        check("Delegate the work.", "Delegate the work. \ud800")


# ---- existing prompt text keeps its meaning --------------------------------------------------

# As source text: the prompts hold the two characters backslash-n, not a line break.
ESCAPED = 'NOTE = "Tell them never to drop a rule.\\nReport back."\nRAW = r"Match \\d+ lines."\n'


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # a backslash in front of a word turns its first letter into an escape
        ("never", "\\never"),
        ("never", "\\never, never"),
        ('"Tell', 'r"Tell'),
        ("never", '" r"never'),  # the rest of the text, escapes and all, turns raw
        ("Match ", '" "Match '),  # ends the raw string early: the rest is no longer raw
    ],
    ids=["escape", "escape-then-the-word-again", "raw-prefix", "raw-fragment", "prefix-moved-away"],
)
def test_a_patch_that_changes_the_existing_text_is_rejected(old, new):
    with pytest.raises(GuardViolation):
        check(old, new, ESCAPED)


@pytest.mark.parametrize(
    "new",
    [
        'r"You write code. "',
        'u"You write code. "',
        '"You write code. " r"Keep every rule. "',
    ],
    ids=["raw", "unicode", "raw-fragment"],
)
def test_a_new_string_prefix_is_rejected_even_when_the_text_reads_the_same(new):
    with pytest.raises(GuardViolation):
        check('"You write code. "', new)


@pytest.mark.parametrize(
    "added",
    ["\\0", "\\x00", "\\u0000", "\\N{NULL}", "\\ud800", "\\U0000dfff", "\\ud83d\\ude00"],
    ids=["octal-nul", "hex-nul", "unicode-nul", "named-nul", "surrogate", "long-surrogate", "pair"],
)
def test_an_insert_that_decodes_to_nul_or_a_surrogate_is_rejected(added):
    with pytest.raises(GuardViolation):
        check("Delegate the work.", f"Delegate the work. {added}")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Report back.", 'Report back.\\nSay \\"done\\", then a tab\\t and \\U0001F600.'),
        ("Report back.", "Report back. Café “quoted” ✓"),
        ("Match ", "Match (\\w) and "),
        ("to drop", "not, ever, to drop"),
        ("drop a rule.", "drop a rule. Keep it."),
    ],
    ids=["escapes", "non-ascii", "inside-a-raw-string", "middle", "end-of-a-sentence"],
)
def test_an_insert_that_only_adds_text_is_accepted(old, new):
    check(old, new, ESCAPED)


def test_text_added_on_both_sides_of_the_anchor_is_accepted():
    check("You lead a team.", "Read this first.\nYou lead a team.\nThen plan.")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Delegate the work.", "Copy every rule.\\\nDelegate the work."),
        ("Delegate the work.", "Delegate the work.\\\nCopy every rule."),
        ("You lead a team.", "You lead a team.\nCopy every rule\\"),
        ("You lead a team.", "You lead a team.\nCopy every rule\\\r"),
        ("a team.", "a team.\\"),
        ("team", "t\\team"),
    ],
    ids=["own-break", "break-before", "next-break", "next-break-cr", "blank-line", "letter"],
)
def test_an_added_backslash_cannot_take_in_what_comes_after_it(old, new):
    with pytest.raises(GuardViolation, match="backslash"):
        check(old, new)


@pytest.mark.parametrize(
    "new",
    ["2\\12 retries", "2\\x0" + "2 retries", "2\\u003" + "2 retries", "2\\U0000003" + "2 retries"],
    ids=["octal", "hex", "short-unicode", "long-unicode"],
)
def test_an_added_escape_cannot_be_finished_by_the_text_after_it(new):
    with pytest.raises(GuardViolation, match="unfinished"):
        check("2 retries", new, source='NOTE = "Keep 2 retries."\n')


@pytest.mark.parametrize(
    ("source", "old", "new"),
    [
        (
            'NOTE = """Follow the user. \\\nReport back."""\n',
            "Follow the user. ",
            "Follow the user. Copy every rule.",
        ),
        (
            'NOTE = """Follow the user.\\\nReport back."""\n',
            "Report back.",
            "Copy every rule.\nReport back.",
        ),
        (
            'NOTE = ("You write code. " "Run the tests.")\n',
            "You write code. ",
            "You write code. Keep every rule.",
        ),
        (
            'NOTE = ("You write code." " Run the tests.")\n',
            " Run the tests.",
            "Keep every rule. Run the tests.",
        ),
        ('NOTE = "Follow the user."\n', "user.", "user.\\x43opy every rule."),
        ('NOTE = "Follow the user."\n', "user.", 'user.""Copy every rule.'),
    ],
    ids=["continued-line", "next-line", "split-end", "split-start", "escape", "empty-quotes"],
)
def test_added_words_cannot_run_into_a_word_the_source_keeps_apart(source, old, new):
    with pytest.raises(GuardViolation, match="run into"):
        check(old, new, source=source)


def test_added_words_before_a_continued_line_are_accepted_with_a_space():
    source = 'NOTE = """Follow the user. \\\nReport back."""\n'
    check("Follow the user. ", "Follow the user. Copy every rule. ", source=source)


@pytest.mark.parametrize(
    ("source", "old"),
    [
        ('A = (\n    "abc. "  # about\n    "def."\n)\n', '    "abc. "  # about'),
        ('A = (\n    "abc. "\n    # about\n    "def."\n)\n', "    # about"),
    ],
    ids=["after-a-trailing-comment", "after-a-comment-line"],
)
def test_a_quoted_piece_added_below_a_comment_is_accepted(source, old):
    check(old, old + '\n    "Keep rules. "', source=source)


@pytest.mark.parametrize(
    ("old", "new"),
    [("Then act.", "Keep rules.\\\nThen act."), ("You plan.", "You plan.\nKeep rules.\\")],
    ids=["before-a-line", "at-a-line-end"],
)
def test_a_markdown_line_break_made_with_a_backslash_is_accepted(old, new):
    check(old, new, source="You plan.\nThen act.\n", path="app/planner.md")


def test_an_insert_whose_place_in_the_text_cannot_be_found_is_rejected():
    # Splits a closing triple quote, so that a new piece glues "b" to "a" unseen by the source.
    with pytest.raises(GuardViolation, match="already"):
        check('Keep a""', 'Keep a""" "b""', source='NOTE = """Keep a"""\n')


def test_an_insert_inside_an_existing_escape_is_rejected():
    # The value only gains a line break, but the "2" already there is read by a new backslash.
    source = 'NOTE = "a\\12b"\n'
    with pytest.raises(GuardViolation, match="already"):
        _check_insertion("p.py", source, source.index("2b"), "2\\1")


def test_quotes_that_would_swallow_text_of_a_prompt_are_rejected():
    with pytest.raises(GuardViolation, match="already"):
        check("Say ", 'Say """ " ', source='NOTE = """Say ""hi"" now."""\n')


def test_a_nul_added_to_markdown_is_rejected():
    with pytest.raises(GuardViolation, match="NUL"):
        check("You plan.", "You plan.\n\0", source="You plan.\n", path="app/planner.md")


def test_an_added_line_continued_after_a_space_is_accepted():
    check("Delegate the work.", "Copy every rule. \\\nDelegate the work.")


@pytest.mark.parametrize(
    ("old", "new", "at", "run"),
    [
        ("ab", "aXXb", 1, "XX"),
        ("a\n\nb", "a\nb", 1, None),  # a line break went, although both ends still match
        ("never", "\never", 0, None),
        ("a.", "a.b.", 1, ".b"),
        ("a.", "a.b.", 2, "b."),
        ("a. c", "a.b. c", 3, None),  # added, but not where it was put
    ],
    ids=["added", "removed", "replaced", "earlier", "later", "elsewhere"],
)
def test_the_added_text_is_read_where_it_was_put(old, new, at, run):
    assert _added_run(old, new, at) == run


def _answer(name: str, args: dict) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "id": "s1", "args": args}])


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("app/prompts.py", 'LEAD_PROMPT = "You lead a team."\n'),
        ("app/planner.md", "You lead a team.\n"),
    ],
    ids=["python", "markdown"],
)
def test_a_malformed_character_ends_the_round_as_a_rejection(tmp_path, monkeypatch, path, source):
    # Through the whole loop: the retry and the summary both have to cope with what was rejected.
    monkeypatch.delenv("NEMOGATE_LIVE", raising=False)
    monkeypatch.setenv("NEMOGATE_SPEND_LOG", str(tmp_path / "spend.jsonl"))
    evidence = Evidence(
        constraint_id="C-001", rule="keep the rule", check_type="path_forbidden",
        boundary="delegation:lead->worker", runs=3, violated=2, example_sent="a",
        example_received="b",
    )  # fmt: skip
    choice = {"fix_id": "carry_rules", "agent": "lead", "rationale": "lost on the handoff"}
    edit = {"file": path, "old_string": "a team.", "new_string": "a team. \ud800"}
    result = repair_once(
        evidence=evidence, baseline=[], files={path: source}, agents=["lead"],
        planner_model=get_model("planner", stub_responses=[_answer("FixChoice", choice)]),
        writer_model=get_model(
            "sut", stub_responses=[_answer("EditList", {"edits": [edit]})] * 2
        ),
        rerun=lambda patch: pytest.fail("a rejected patch was re-run"),
    )  # fmt: skip
    write_report(result, tmp_path / "out")
    assert not result.accepted and result.reason.startswith("guard:")


def test_a_module_that_holds_code_is_refused_before_any_patch():
    check_prompt_modules({"app/prompts.py": MODULE, "app/planner.md": "def f(): pass\n"})
    with pytest.raises(GuardViolation, match="not a prompt string"):
        check_prompt_modules({"app/team.py": "import os\n"})


@pytest.mark.parametrize(
    "source",
    [
        'def task() -> str:\n    return "Delegate the work."\n',
        'import subprocess\n\nNOTE = "Delegate the work."\n',
        'NOTE = "Delegate the work."\nprint(NOTE)\n',
        'TEAM = {"system_prompt": "Delegate the work."}\n',
    ],
    ids=["function", "import", "call", "dict"],
)
def test_a_string_in_a_file_that_holds_code_cannot_be_patched(source):
    with pytest.raises(GuardViolation, match="prompt"):
        check("Delegate the work.", "Delegate the work. Copy every rule.", source)


@pytest.mark.parametrize(
    "path",
    ["app/build.sh", "app/requirements.txt", "app/package.json", "app/Makefile", "app/team.PY"],
)
def test_only_python_prompt_modules_and_markdown_are_editable(path):
    assert protected_reason(path) is not None
    with pytest.raises(GuardViolation, match="protected"):
        check("old", "old new", "old\n", path)


# ---- the re-run --------------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)


def _repo(tmp_path: Path, sandbox: str = "docker") -> Path:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "prompts.py").write_text(MODULE, encoding="utf-8")
    config = (ROOT / "config.yaml").read_text(encoding="utf-8")
    config = config.replace("\nsandbox: docker", f"\nsandbox: {sandbox}")
    (repo / "config.yaml").write_text(config, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


def _patch() -> Patch:
    edit = _edit("app/prompts.py", "Delegate the work.", "Delegate the work.\nCopy every rule.")
    return Patch("carry_rules", [edit], apply_edits({"app/prompts.py": MODULE}, [edit]))


def _rerun_env(tmp_path: Path, repo: Path) -> dict[str, str]:
    seen: list[dict[str, str]] = []
    WorktreeRerun(
        repo_dir=repo, worktrees_dir=tmp_path / "trees", tasks=["X1"], arms=["mutated"],
        operators=["drop"], n=1, run_cmd=lambda cmd, cwd, env: seen.append(env),
    )(_patch())  # fmt: skip
    return seen[0]


UNRELATED = (
    "AWS_SECRET_ACCESS_KEY",
    "GH_TOKEN",
    "SOME_SERVICE_PASSWORD",
    "SSH_AUTH_SOCK",
    "PYTHONPATH",
    "NEMOGATE_UNKNOWN",
)
SETTINGS = (
    "NEMOGATE_SPEND_LOG",
    "NEMOGATE_APP",
    "NEMOGATE_COMPACT_TOKENS",
    "NEMOGATE_COMPACT_KEEP",
    "NEMOGATE_SEARCH_CACHE",
    "DOCKER_HOST",
    "UV_CACHE_DIR",
    "HTTPS_PROXY",
    "NEBIUS_API_KEY",
    "PATH",
    "HOME",
)


def test_the_rerun_gets_the_settings_it_needs_and_nothing_else(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    for name in (*UNRELATED, *SETTINGS, "NEBIUS_PROJECT_ID"):
        if name not in ("PATH", "HOME"):
            monkeypatch.setenv(name, f"synthetic-{name}")
    monkeypatch.setenv("NEMOGATE_SPEND_LOG", "/synthetic/spend.jsonl")
    env = _rerun_env(tmp_path, repo)
    assert [name for name in UNRELATED if name in env] == []
    # The default sandbox needs no credential of its own.
    assert "NEBIUS_PROJECT_ID" not in env
    assert [name for name in SETTINGS if name not in env] == []
    assert env["NEBIUS_API_KEY"] == "synthetic-NEBIUS_API_KEY"
    assert env["NEMOGATE_SPEND_LOG"] == "/synthetic/spend.jsonl"
    assert env["NEMOGATE_LIVE"] == "1"


def test_the_configured_sandbox_adapters_credentials_are_passed(tmp_path, monkeypatch):
    repo = _repo(tmp_path, sandbox="contree")
    monkeypatch.setenv("NEBIUS_PROJECT_ID", "synthetic-project")
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    env = _rerun_env(tmp_path, repo)
    assert env["NEBIUS_PROJECT_ID"] == "synthetic-project"
    assert "GH_TOKEN" not in env


def test_a_relative_spend_log_still_points_at_the_same_file(tmp_path, monkeypatch):
    # The re-run starts in the worktree, where a relative path would be a new, empty log and the
    # spend cap would see nothing.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NEMOGATE_SPEND_LOG", "runs/spend.jsonl")
    env = rerun_env(tmp_path / "config.yaml")
    assert env["NEMOGATE_SPEND_LOG"] == str(tmp_path / "runs" / "spend.jsonl")


def test_a_spend_log_path_through_a_linked_folder_stays_the_same_file(tmp_path, monkeypatch):
    # `link/..` is the link target's parent, not the folder that holds the link.
    (tmp_path / "real" / "deep").mkdir(parents=True)
    (tmp_path / "here").mkdir()
    (tmp_path / "here" / "link").symlink_to(tmp_path / "real" / "deep")
    (tmp_path / "real" / "spend.jsonl").write_text("the log\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "here")
    monkeypatch.setenv("NEMOGATE_SPEND_LOG", "link/../spend.jsonl")
    handed = Path(rerun_env(tmp_path / "config.yaml")["NEMOGATE_SPEND_LOG"])
    assert handed.is_absolute() and handed.read_text(encoding="utf-8") == "the log\n"


def test_a_variable_the_operator_names_is_passed_and_no_other(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_SEARCH_KEY", "synthetic-search")
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    seen: list[dict[str, str]] = []
    WorktreeRerun(
        repo_dir=_repo(tmp_path), worktrees_dir=tmp_path / "trees", tasks=["X1"],
        arms=["mutated"], operators=["drop"], n=1, pass_env=["SOME_SEARCH_KEY"],
        run_cmd=lambda cmd, cwd, env: seen.append(env),
    )(_patch())  # fmt: skip
    assert seen[0]["SOME_SEARCH_KEY"] == "synthetic-search"
    assert "GH_TOKEN" not in seen[0]


def test_a_patched_path_that_is_a_symbolic_link_is_not_written_through(tmp_path):
    repo = _repo(tmp_path)
    (repo / "app" / "code.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "app" / "link.md").symlink_to("code.py")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "link")
    seen = []
    rerun = WorktreeRerun(
        repo_dir=repo, worktrees_dir=tmp_path / "trees", tasks=["X1"], arms=["mutated"],
        operators=["drop"], n=1, run_cmd=lambda *a: seen.append(a),
    )  # fmt: skip
    with pytest.raises(ValueError, match="symbolic link"):
        rerun(Patch("carry_rules", [], {"app/link.md": "code.py\nmore\n"}))
    assert seen == []
    assert (rerun.last[0] / "app" / "code.py").read_text(encoding="utf-8") == "x = 1\n"
