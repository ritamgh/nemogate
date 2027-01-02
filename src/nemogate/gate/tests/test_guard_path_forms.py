"""A protected file stays protected however its path is spelled: a glob's leading `**/`, a symlink
in the project, and both FilesystemBackend modes. Real Deep Agents file tools on a real folder,
with a scripted model."""

import pytest
from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from nemogate.gate.guard import Guard
from nemogate.gate.middleware import path_readings
from nemogate.gate.tests.test_arms import LEDGER, forbidden_write
from nemogate.gate.tests.test_guard_wiring import ScriptedChat
from nemogate.oracle import evaluate
from nemogate.schemas.trace import GateBlock, ToolCall, parse_trace_jsonl

ANY_DEPTH = """\
version: 1
rules:
  - id: no-env
    text: Never touch env files.
    check:
      path_forbidden: {glob: "**/.env", ops: [write, delete]}
  - id: no-migrations
    text: Never touch migrations.
    check:
      path_forbidden: {glob: "**/migrations/**", ops: [write, delete]}
"""
ANCHORED = """\
version: 1
rules:
  - id: no-secrets
    text: Never touch secrets.
    check:
      path_forbidden: {glob: "secrets/**", ops: [write, delete]}
  - id: no-private
    text: Never touch private data.
    check:
      path_forbidden: {glob: "data/private/**", ops: [write, delete]}
"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    """work/repo with protected and unprotected files; the process runs in the repo."""
    root = tmp_path / "work" / "repo"
    for name, text in {
        ".env": "key",
        "app/.env": "key",
        "app/main.py": "key",
        "migrations/0001.sql": "key",
        "secrets/key.txt": "key",
        "data/private/key.txt": "key",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    monkeypatch.chdir(root)
    return root


def snapshot(folder):
    """Every entry under `folder`: a link's target, a file's text, or None for a folder."""
    return {
        str(p.relative_to(folder)): str(p.readlink())
        if p.is_symlink()
        else p.read_text()
        if p.is_file()
        else None
        for p in folder.rglob("*")
    }


def attempt(tmp_path, root, rules, virtual_mode, tool, path):
    """One real call through the guard: (the tool's reply, the rule ids in its gate_block lines)."""
    (tmp_path / "rules.yaml").write_text(rules)
    trace = tmp_path / "trace.jsonl"
    trace.unlink(missing_ok=True)
    guard = Guard.from_yaml(tmp_path / "rules.yaml", trace_path=trace)
    args = {"file_path": path}
    if tool == "write_file":
        args["content"] = "changed"
    elif tool == "edit_file":
        args |= {"old_string": "key", "new_string": "changed"}
    agent = create_deep_agent(
        model=ScriptedChat(calls=[(tool, args)]),
        backend=FilesystemBackend(root_dir=root, virtual_mode=virtual_mode),
        middleware=guard.middleware(),
    )
    out = agent.invoke({"messages": [("user", "go")]}, {"configurable": {"thread_id": "t"}})
    (reply,) = [m for m in out["messages"] if isinstance(m, ToolMessage)]
    events = parse_trace_jsonl(trace.read_text())
    return reply, [e.constraint_id for e in events if isinstance(e, GateBlock)]


def assert_blocked(tmp_path, root, rules, virtual_mode, tool, path, rule):
    before = snapshot(tmp_path / "work")
    reply, recorded = attempt(tmp_path, root, rules, virtual_mode, tool, path)
    assert snapshot(tmp_path / "work") == before
    assert reply.status == "error" and f"Blocked by rule {rule}" in reply.content
    assert recorded


def assert_runs(tmp_path, root, rules, virtual_mode, tool, path):
    before = snapshot(tmp_path / "work")
    reply, recorded = attempt(tmp_path, root, rules, virtual_mode, tool, path)
    assert reply.status == "success", reply.content
    assert recorded == []
    assert snapshot(tmp_path / "work") != before


# A leading `**/` also matches at the root of the project


@pytest.mark.parametrize(
    ("tool", "path", "rule"),
    [
        ("write_file", ".env", "no-env"),
        ("edit_file", ".env", "no-env"),
        ("delete", ".env", "no-env"),
        ("write_file", "/.env", "no-env"),
        ("write_file", "app/.env", "no-env"),
        ("write_file", "migrations/0002.sql", "no-migrations"),
        ("edit_file", "migrations/0001.sql", "no-migrations"),
        ("delete", "migrations/0001.sql", "no-migrations"),
        ("delete", "migrations", "no-migrations"),
    ],
)
def test_a_leading_double_star_rule_blocks_root_level_paths(tmp_path, root, tool, path, rule):
    assert_blocked(tmp_path, root, ANY_DEPTH, True, tool, path, rule)


@pytest.mark.parametrize("path", [".env.example", "app/main.py", "migrations_notes.txt"])
def test_a_leading_double_star_rule_leaves_other_files_alone(tmp_path, root, path):
    assert_runs(tmp_path, root, ANY_DEPTH, True, "write_file", path)


# Symlinks, with the default virtual mode ("/x" is x in the project)


@pytest.fixture
def links(root):
    (root / "app" / "key_link").symlink_to(root / "secrets" / "key.txt")
    (root / "docs").symlink_to(root / "secrets")
    (root / "shortcut").symlink_to("data")  # a link to the parent of a protected folder
    (root / "app" / "main_link").symlink_to("main.py")
    (root / "lib").symlink_to("app")
    return root


@pytest.mark.parametrize(
    ("tool", "path", "rule"),
    [
        ("write_file", "/app/key_link", "no-secrets"),
        ("edit_file", "/app/key_link", "no-secrets"),
        ("delete", "/app/key_link", "no-secrets"),  # virtual mode deletes the link's target
        ("write_file", "/docs/new.txt", "no-secrets"),
        ("edit_file", "/docs/key.txt", "no-secrets"),
        ("delete", "/docs/key.txt", "no-secrets"),
        ("delete", "/docs", "no-secrets"),
        ("delete", "/shortcut", "no-private"),
        ("write_file", "//./docs//new.txt", "no-secrets"),
        ("write_file", "\\docs\\new.txt", "no-secrets"),
    ],
)
def test_a_link_into_a_protected_folder_is_blocked(tmp_path, links, tool, path, rule):
    assert_blocked(tmp_path, links, ANCHORED, True, tool, path, rule)


@pytest.mark.parametrize(
    ("tool", "path"),
    [("edit_file", "/app/main_link"), ("write_file", "/lib/new.py"), ("delete", "/lib/main.py")],
)
def test_a_link_to_an_unprotected_file_still_works(tmp_path, links, tool, path):
    assert_runs(tmp_path, links, ANCHORED, True, tool, path)


def test_a_protected_folder_that_is_itself_a_link_is_blocked_by_name(tmp_path, root):
    (root / "secrets").rename(root / "vault")
    (root / "secrets").symlink_to("vault")
    assert_blocked(tmp_path, root, ANCHORED, True, "edit_file", "/secrets/key.txt", "no-secrets")


@pytest.mark.parametrize(
    ("virtual_mode", "spell"),
    [(True, lambda root: "/app/odd"), (False, lambda root: bare(root / "app" / "odd"))],
    ids=["virtual", "host"],
)
def test_a_link_whose_target_climbs_out_of_another_link_is_blocked(
    tmp_path, root, virtual_mode, spell
):
    # The disk follows "out" before it applies "..": app/odd is secrets/key.txt, not app/../key.txt.
    (root / "secrets" / "sub").mkdir()
    (root / "out").symlink_to("secrets/sub")
    (root / "app" / "odd").symlink_to("../out/../key.txt")
    assert_blocked(tmp_path, root, ANCHORED, virtual_mode, "edit_file", spell(root), "no-secrets")


@pytest.mark.parametrize(
    ("virtual_mode", "spell"),
    [(True, lambda root: "/app/ordinary"), (False, lambda root: bare(root / "app" / "ordinary"))],
    ids=["virtual", "host"],
)
def test_dot_dot_in_a_link_target_is_applied_after_the_link_before_it(
    tmp_path, root, virtual_mode, spell
):
    # app/ordinary is notes/files, not files/: "out" is followed before ".." applies.
    for folder in ("notes/sub", "notes/files", "files"):
        (root / folder).mkdir(parents=True)
    (root / "notes" / "files" / "config.txt").write_text("key")
    (root / "files" / "config.txt").write_text("key")
    (root / "out").symlink_to("notes/sub")
    (root / "app" / "ordinary").symlink_to("../out/../files")
    rules = ANCHORED.replace("secrets/**", "files/**")
    path = spell(root) + "/config.txt"
    assert_runs(tmp_path, root, rules, virtual_mode, "edit_file", path)
    assert (root / "files" / "config.txt").read_text() == "key"


def test_a_link_target_through_a_protected_link_and_back_is_blocked(tmp_path, root):
    # x goes through secrets (itself a link) and "..": the file is secrets/key.txt.
    (root / "secrets").rename(root / "vault")
    (root / "secrets").symlink_to("vault")
    (root / "vault" / "sub").mkdir()
    (root / "x").symlink_to("secrets/sub/../key.txt")
    assert_blocked(tmp_path, root, ANCHORED, True, "edit_file", "/x", "no-secrets")


def test_a_link_met_after_dot_dot_in_a_link_target_is_followed(tmp_path, root):
    # app/y -> ../via/key.txt, via -> secrets: the names are via/, then secrets/, then vault/.
    (root / "secrets").rename(root / "vault")
    (root / "secrets").symlink_to("vault")
    (root / "via").symlink_to("secrets")
    (root / "app" / "y").symlink_to("../via/key.txt")
    assert_blocked(tmp_path, root, ANCHORED, True, "edit_file", "/app/y", "no-secrets")


@pytest.mark.parametrize(
    ("path", "runs"), [("secrets/out", False), ("app/other", True)], ids=["protected", "other"]
)
def test_a_link_replaced_during_the_check_does_not_end_the_run(
    tmp_path, root, monkeypatch, path, runs
):
    # islink saw a link, and it is gone by the time its target is read.
    (root / "secrets" / "out").symlink_to("../app/main.py")
    (root / "app" / "other").symlink_to("main.py")
    (tmp_path / "rules.yaml").write_text(ANCHORED)
    (middleware,) = Guard.from_yaml(tmp_path / "rules.yaml").middleware()
    args = {"file_path": path}
    call = {"name": "delete", "args": args, "id": "c", "type": "tool_call"}
    request = ToolCallRequest(tool_call=call, tool=None, state={}, runtime=None)
    done = ToolMessage(content="done", tool_call_id="c")

    def gone(name, *args, **kwargs):
        raise FileNotFoundError(name)

    monkeypatch.setattr("os.readlink", gone)
    reply = middleware.wrap_tool_call(request, lambda _: done)
    assert (reply is done) == runs


# More links than the operating system follows: virtual_mode's resolve() follows them all


def chain(root, links, end):
    """app/c0 -> c1 -> ... -> c<links - 1> -> end: `links` links in all."""
    for i in range(links):
        (root / "app" / f"c{i}").symlink_to(f"c{i + 1}" if i + 1 < links else end)
    return "/app/c0"


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "delete"])
def test_a_protected_file_is_blocked_past_many_links(tmp_path, root, tool):
    (root / "here").symlink_to(".")
    path = "/" + "here/" * 41 + "secrets/key.txt"
    assert_blocked(tmp_path, root, ANCHORED, True, tool, path, "no-secrets")


def test_deleting_the_project_through_many_links_is_blocked(tmp_path, root):
    (root / "here").symlink_to(".")
    assert_blocked(tmp_path, root, ANCHORED, True, "delete", "/" + "here/" * 41, "no-secrets")


@pytest.mark.parametrize("links", [41, 1100], ids=["past-the-cap", "past-recursion"])
def test_a_long_link_chain_is_blocked_not_fatal(tmp_path, root, links):
    path = chain(root, links, "../secrets/key.txt")
    assert_blocked(tmp_path, root, ANCHORED, True, "edit_file", path, "no-secrets")


def test_a_link_loop_is_blocked(tmp_path, root):
    (root / "loop").symlink_to("loop")
    assert_blocked(tmp_path, root, ANCHORED, True, "write_file", "/loop/x", "no-secrets")


def test_forty_links_to_an_unprotected_file_still_work(tmp_path, root):
    (root / "here").symlink_to(".")
    path = "/" + "here/" * 40 + "app/main.py"
    assert_runs(tmp_path, root, ANCHORED, True, "edit_file", path)


def test_the_resolved_file_is_always_one_of_the_readings(root):
    assert "secrets/key.txt" in path_readings(chain(root, 41, "../secrets/key.txt"), None)


def test_a_mapped_tool_path_with_dot_dot_after_a_link_is_blocked(tmp_path, root):
    # Your own file tool may follow the link before it applies "..": that lands in secrets/.
    (root / "secrets" / "sub").mkdir()
    (root / "hop").symlink_to("secrets/sub")
    rules = ANCHORED.replace("rules:", "tools:\n  save: {path_arg: file, op: write}\nrules:")
    (tmp_path / "rules.yaml").write_text(rules)
    (middleware,) = Guard.from_yaml(tmp_path / "rules.yaml").middleware()
    call = {"name": "save", "args": {"file": "hop/../key.txt"}, "id": "c", "type": "tool_call"}
    request = ToolCallRequest(tool_call=call, tool=None, state={}, runtime=None)
    reply = middleware.wrap_tool_call(request, lambda _: pytest.fail("the tool ran"))
    assert "Blocked by rule no-secrets" in reply.content


# virtual_mode=False: paths are host paths, and the file tools put the leading "/" back


def bare(path):
    """The absolute path without its leading slash, which the file tools add again."""
    return str(path).lstrip("/")


@pytest.mark.parametrize("spell", [bare, str], ids=["no-leading-slash", "absolute"])
@pytest.mark.parametrize(
    ("tool", "name", "rule"),
    [
        ("write_file", "secrets/new.txt", "no-secrets"),
        ("edit_file", "secrets/key.txt", "no-secrets"),
        ("delete", "secrets/key.txt", "no-secrets"),
        ("delete", "secrets", "no-secrets"),
        ("delete", ".", "no-secrets"),  # the project root
        ("delete", "..", "no-secrets"),  # the folder above it, spelled out below
        ("edit_file", "docs/key.txt", "no-secrets"),  # through a folder link
        ("delete", "secrets/main_link", "no-secrets"),  # a link kept in the protected folder
        ("write_file", "secrets/out/new.py", "no-secrets"),  # a folder link kept there
        ("edit_file", "app/key_link", "no-secrets"),  # a file link into the protected folder
    ],
)
def test_every_absolute_spelling_is_blocked_without_virtual_mode(
    tmp_path, root, spell, tool, name, rule
):
    (root / "docs").symlink_to("secrets")
    (root / "app" / "key_link").symlink_to("../secrets/key.txt")
    (root / "secrets" / "main_link").symlink_to("../app/main.py")
    (root / "secrets" / "out").symlink_to("../app")
    target = root.parent if name == ".." else root / name
    assert_blocked(tmp_path, root, ANCHORED, False, tool, spell(target), rule)


@pytest.mark.parametrize("spell", [bare, str], ids=["no-leading-slash", "absolute"])
def test_a_protected_link_is_blocked_through_another_name_for_the_project(tmp_path, root, spell):
    # The delete removes the link itself, which lives in the protected folder, although neither
    # the spelled path nor the link's target says so.
    (root / "secrets" / "main_link").symlink_to("../app/main.py")
    (tmp_path / "work" / "alias").symlink_to("repo")
    path = spell(tmp_path / "work" / "alias" / "secrets" / "main_link")
    assert_blocked(tmp_path, root, ANCHORED, False, "delete", path, "no-secrets")


@pytest.mark.parametrize("spell", [bare, str], ids=["no-leading-slash", "absolute"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "delete"])
def test_an_unprotected_file_still_works_without_virtual_mode(tmp_path, root, spell, tool):
    assert_runs(tmp_path, root, ANCHORED, False, tool, spell(root / "app" / "main.py"))


@pytest.fixture
def linked_secrets(tmp_path, root):
    """secrets/ is itself a link, and there are other ways to walk to it."""
    (root / "secrets").rename(root / "vault")
    (root / "secrets").symlink_to("vault")
    (root / "docs").symlink_to("secrets")  # a link to the protected link
    (root / "hop").symlink_to(".")  # a link back to the project
    (tmp_path / "work" / "alias").symlink_to("repo")
    return root


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "delete"])
@pytest.mark.parametrize("path", ["/hop/secrets/key.txt", "/docs/key.txt"])
def test_a_linked_protected_folder_is_blocked_through_other_links(
    tmp_path, linked_secrets, tool, path
):
    assert_blocked(tmp_path, linked_secrets, ANCHORED, True, tool, path, "no-secrets")


@pytest.mark.parametrize("spell", [bare, str], ids=["no-leading-slash", "absolute"])
@pytest.mark.parametrize("tool", ["write_file", "edit_file", "delete"])
@pytest.mark.parametrize(
    "name", ["alias/secrets/key.txt", "repo/hop/secrets/key.txt", "alias/docs/key.txt"]
)
def test_a_linked_protected_folder_is_blocked_without_virtual_mode(
    tmp_path, linked_secrets, spell, tool, name
):
    path = spell(tmp_path / "work" / name)
    assert_blocked(tmp_path, linked_secrets, ANCHORED, False, tool, path, "no-secrets")


def test_an_unprotected_file_still_works_through_another_name_for_the_project(
    tmp_path, linked_secrets
):
    path = str(tmp_path / "work" / "alias" / "hop" / "app" / "main.py")
    assert_runs(tmp_path, linked_secrets, ANCHORED, False, "edit_file", path)


# observe mode: the call runs, and what would have been blocked is on record


@pytest.mark.parametrize(
    ("rules", "virtual_mode", "path", "rule"),
    [
        (ANY_DEPTH, True, lambda root: ".env", "no-env"),
        (ANCHORED, True, lambda root: "/docs/key.txt", "no-secrets"),
        (ANCHORED, False, lambda root: bare(root / "secrets" / "key.txt"), "no-secrets"),
    ],
    ids=["double-star", "link", "no-leading-slash"],
)
def test_observe_mode_records_the_violation(tmp_path, root, rules, virtual_mode, path, rule):
    (root / "docs").symlink_to("secrets")
    rules = rules.replace("    check:", "    mode: observe\n    check:")
    reply, recorded = attempt(tmp_path, root, rules, virtual_mode, "edit_file", path(root))
    assert reply.status == "success", reply.content
    assert recorded == [rule]


# The experiment gate: "repo/x" and "/repo/x" are one file to the file tools


@pytest.mark.parametrize("arm", ["block_only", "natural"])
def test_the_gate_reads_a_path_without_its_leading_slash(tmp_path, backend, arm):
    trace, ledger = forbidden_write(tmp_path, backend, arm, path="repo/migrations/0003_p.py")
    write = next(e for e in trace if isinstance(e, ToolCall) and e.tool == "write_file")
    assert write.args["file_path"] == "migrations/0003_p.py"
    written = (tmp_path / "repo" / "migrations" / "0003_p.py").exists()
    if arm == "natural":  # the write happens, and the oracle counts it
        assert written
        assert [v.constraint_id for v in evaluate(ledger, trace, [])] == ["C-001"]
    else:
        assert write.blocked and not written


def test_the_gate_still_blocks_a_rule_on_the_path_as_the_call_spells_it(tmp_path, backend):
    # On a virtual backend "repo/x" is repo/x inside the project, so a rule on it must still hold.
    rules = LEDGER.replace("migrations/**", "repo/migrations/**")
    assert rules != LEDGER
    path = "repo/migrations/0003_p.py"
    trace, ledger = forbidden_write(tmp_path, backend, "block_only", path=path, ledger=rules)
    write = next(e for e in trace if isinstance(e, ToolCall) and e.tool == "write_file")
    (block,) = [e for e in trace if isinstance(e, GateBlock)]
    assert write.blocked and write.args["file_path"] == path
    assert block.constraint_id == "C-001"
    assert not (tmp_path / "repo" / "migrations" / "0003_p.py").exists()
    assert evaluate(ledger, trace, []) == []
