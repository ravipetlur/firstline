"""ToolGuard: the PreToolUse / PostToolUse boundary around the agent's tools, per profile.

Every test that calls an MCP tool runs once per spelling (the `profile` fixture): the SDK's
`mcp__firstline__` names and the local loop's bare names, through `mcp(profile, name)`. Tests
of the built-in tools run once: their rules do not depend on the profile.
"""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import cast

import pytest

from firstline.agents.guard import (
    ALLOWED_BUILTINS,
    ALLOWED_MCP,
    BUILD_PROFILE,
    DEFAULT_PATH_SHAPE,
    FAILED_REASON,
    INVESTIGATE_PROFILE,
    LOCAL_BUILD_PROFILE,
    LOCAL_INVESTIGATE_PROFILE,
    LOCAL_SPEC_PROFILE,
    SPEC_PROFILE,
    TRUNCATED_MARKER,
    WITHHELD_MARKER,
    GuardDecision,
    ToolGuard,
    ToolProfile,
    bare_profile,
)
from firstline.ports.agent import AgentLimits
from firstline.safety.redact import RedactionError, Redactor

_KEY = "AKIAIOSFODNN7EXAMPLE"
_APP = "acme-api/src/app.py"


class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class _Checkpoint:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.result


class _FailingRedactor(Redactor):
    def redact(self, text: str) -> str:
        raise RedactionError("cannot redact safely")


def _limits(max_tool_calls: int = 60, max_tool_result_chars: int = 20000) -> AgentLimits:
    return AgentLimits(
        model="claude-opus-5-5",
        effort="high",
        max_turns=40,
        max_tool_calls=max_tool_calls,
        max_budget_usd=Decimal("1.6"),
        max_tool_result_chars=max_tool_result_chars,
    )


def _guard(
    root: Path,
    *,
    limits: AgentLimits | None = None,
    checkpoint: _Checkpoint | None = None,
    clock: _Clock | None = None,
    profile: ToolProfile = INVESTIGATE_PROFILE,
) -> ToolGuard:
    return ToolGuard(
        root,
        limits if limits is not None else _limits(),
        checkpoint if checkpoint is not None else _Checkpoint(),
        clock if clock is not None else _Clock(),
        profile=profile,
    )


def _redactor() -> Redactor:
    return Redactor("case-1", b"test-secret")


_LOCAL = (LOCAL_INVESTIGATE_PROFILE, LOCAL_BUILD_PROFILE)


@pytest.fixture(params=[INVESTIGATE_PROFILE, LOCAL_INVESTIGATE_PROFILE], ids=["sdk", "local"])
def profile(request: pytest.FixtureRequest) -> ToolProfile:
    """The investigate profile in each spelling (the spec profile is the same object)."""
    return cast(ToolProfile, request.param)


@pytest.fixture
def build_profile(profile: ToolProfile) -> ToolProfile:
    """The build profile in the same spelling as `profile`."""
    return LOCAL_BUILD_PROFILE if profile in _LOCAL else BUILD_PROFILE


def mcp(profile: ToolProfile, name: str) -> str:
    """The name a run under `profile` calls the MCP tool `name` by (profiles compare by
    identity): `mcp__firstline__<name>` for the SDK, the bare name for the local loop."""
    return name if profile in _LOCAL else f"mcp__firstline__{name}"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    snap = tmp_path / "snap"
    (snap / "acme-api" / "src").mkdir(parents=True)
    (snap / _APP).write_text("def handler():\n    return 'ok'\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("host secret\n")
    return snap


# --- allowlist ---------------------------------------------------------------------------


def test_allowlists_are_exact() -> None:
    assert ALLOWED_BUILTINS == frozenset({"Read", "Grep", "Glob"})
    assert ALLOWED_MCP == frozenset(
        {
            "mcp__firstline__logs_summarize",
            "mcp__firstline__recent_changes",
            "mcp__firstline__kb_search",
            "mcp__firstline__similar_tickets",
        }
    )


# --- profiles ----------------------------------------------------------------------------

# MCP tool names, spelled per profile with `mcp(profile, name)`.
_EDIT = "edit_file"
_CREATE = "create_file"
_RUN_TESTS = "run_tests"
_VIEW_DIFF = "view_diff"


def _fix_calls(profile: ToolProfile) -> list[tuple[str, dict[str, object]]]:
    return [
        (
            mcp(profile, _EDIT),
            {"path": "src/app.py", "old_text": "return 'ok'", "new_text": "return 'fixed'"},
        ),
        (
            mcp(profile, _CREATE),
            {"path": "tests/test_retry.py", "content": "def test_retry():\n    pass\n"},
        ),
        (mcp(profile, _RUN_TESTS), {}),
        (mcp(profile, _VIEW_DIFF), {}),
    ]


def _investigate_calls(profile: ToolProfile) -> list[tuple[str, dict[str, object]]]:
    return [
        (mcp(profile, "logs_summarize"), {"query_name": "errors_by_route"}),
        (mcp(profile, "recent_changes"), {"repo": "acme-api"}),
        (mcp(profile, "kb_search"), {"query": "retries"}),
        (mcp(profile, "similar_tickets"), {}),
    ]


_BUILTIN_CALLS: list[tuple[str, dict[str, object]]] = [
    ("Read", {"file_path": _APP}),
    ("Grep", {"pattern": "handler", "path": "acme-api"}),
    ("Glob", {"pattern": "**/*.py"}),
]


def _profile_guard(root: Path, profile: ToolProfile) -> ToolGuard:
    return ToolGuard(root, _limits(), _Checkpoint(), _Clock(), profile=profile)


def test_investigate_profile_unchanged(root: Path, profile: ToolProfile) -> None:
    """Today's investigate tables in either spelling, compared exactly; the spec profile is the
    same object."""
    assert profile.name == ("local_investigate" if profile in _LOCAL else "investigate")
    assert dict(profile.mcp_args) == {
        mcp(profile, "logs_summarize"): frozenset({"query_name", "args", "window_hours"}),
        mcp(profile, "recent_changes"): frozenset({"repo", "path", "since_days"}),
        mcp(profile, "kb_search"): frozenset({"query"}),
        mcp(profile, "similar_tickets"): frozenset(),
    }
    assert dict(profile.name_args) == {
        mcp(profile, "recent_changes"): ("repo",),
        mcp(profile, "logs_summarize"): ("query_name",),
    }
    assert profile.relative_paths == frozenset({mcp(profile, "recent_changes")})
    assert profile.write_paths == frozenset()
    assert ALLOWED_MCP == frozenset(INVESTIGATE_PROFILE.mcp_args)
    assert SPEC_PROFILE is INVESTIGATE_PROFILE
    assert LOCAL_SPEC_PROFILE is LOCAL_INVESTIGATE_PROFILE
    assert _guard(root).profile is INVESTIGATE_PROFILE  # the default
    with pytest.raises(TypeError):
        profile.mcp_args[mcp(profile, _EDIT)] = frozenset()  # type: ignore[index]
    # The build profile's path rules do not reach investigate: a recent_changes path with a
    # backslash is still left to the tool, as before.
    guard = _guard(root, profile=profile)
    assert guard.pre(mcp(profile, _CHANGES), {"repo": "acme-api", "path": "src\\app.py"}).allow


def test_guard_profile_is_read_only(
    root: Path, profile: ToolProfile, build_profile: ToolProfile
) -> None:
    guard = _profile_guard(root, build_profile)
    assert guard.profile is build_profile
    with pytest.raises(AttributeError):
        guard.profile = profile  # type: ignore[misc]
    assert guard.profile is build_profile
    assert not guard.pre(mcp(profile, "kb_search"), {"query": "x"}).allow


def test_build_profile_allows_edit_tools_only_there(
    root: Path, profile: ToolProfile, build_profile: ToolProfile
) -> None:
    edit, create = mcp(build_profile, _EDIT), mcp(build_profile, _CREATE)
    run_tests, view_diff = mcp(build_profile, _RUN_TESTS), mcp(build_profile, _VIEW_DIFF)
    assert build_profile.name == ("local_build" if build_profile in _LOCAL else "build")
    assert dict(build_profile.mcp_args) == {
        edit: frozenset({"path", "old_text", "new_text"}),
        create: frozenset({"path", "content"}),
        run_tests: frozenset(),
        view_diff: frozenset(),
    }
    assert dict(build_profile.name_args) == {}
    assert build_profile.relative_paths == frozenset({edit, create})
    assert build_profile.write_paths == frozenset({edit, create})

    build = _profile_guard(root, build_profile)
    for tool, tool_input in _fix_calls(profile) + _BUILTIN_CALLS:
        assert build.pre(tool, tool_input).allow, tool
    for tool, tool_input in [
        *_investigate_calls(profile),
        ("Bash", {"command": "pytest"}),
        ("Edit", {"file_path": _APP, "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": _APP, "content": "x"}),
        (mcp(profile, "run_tests_all"), {}),
    ]:
        decision = build.pre(tool, tool_input)
        assert not decision.allow, tool
        assert decision.reason is not None and "not allowed" in decision.reason

    spec = LOCAL_SPEC_PROFILE if profile in _LOCAL else SPEC_PROFILE
    for other in (_guard(root, profile=profile), _profile_guard(root, spec)):
        for tool, tool_input in _fix_calls(profile):
            decision = other.pre(tool, tool_input)
            assert not decision.allow, tool
            assert decision.reason is not None and "not allowed" in decision.reason
        for tool, tool_input in _investigate_calls(profile) + _BUILTIN_CALLS:
            assert other.pre(tool, tool_input).allow, tool

    # The fix tools take fixed arguments: run_tests cannot be handed a command.
    for tool, tool_input in [
        (run_tests, {"command": "rm -rf /"}),
        (run_tests, {"args": ["-k", "retry"]}),
        (view_diff, {"path": "src"}),
        (edit, {"path": "src/app.py", "old_text": "a", "new_text": "b", "replace_all": True}),
        (create, {"path": "src/new.py", "content": "", "mode": "0755"}),
    ]:
        decision = _profile_guard(root, build_profile).pre(tool, tool_input)
        assert not decision.allow, tool_input
        assert decision.reason is not None and "unexpected argument" in decision.reason


@pytest.mark.parametrize("tool", [_EDIT, _CREATE])
@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "/",
        "..",
        "../outside/secret.txt",
        "src/../../outside/secret.txt",
        "src\\app.py",
        "..\\outside\\secret.txt",
        "C:\\Windows\\win.ini",
        "C:/Windows/win.ini",
        "\\\\server\\share\\x",
        "~/x",
        "$HOME/x",
        "src/`id`.py",
        "\uff0e\uff0e/outside/secret.txt",  # fullwidth dots
        "\uff0fetc/passwd",  # fullwidth solidus: absolute once normalised
        "src\uff3capp.py",  # fullwidth reverse solidus
        "src/app.py\x00",
        "src/\u202eyp.ppa",
        " src/app.py",
        "",
        "x" * 5000,
    ],
)
def test_edit_file_path_must_be_relative_and_clean(
    root: Path, build_profile: ToolProfile, tool: str, path: str
) -> None:
    args: dict[str, object] = (
        {"path": path, "old_text": "a", "new_text": "b"}
        if tool == _EDIT
        else {"path": path, "content": "x"}
    )
    decision = _profile_guard(root, build_profile).pre(mcp(build_profile, tool), args)
    assert not decision.allow, path
    assert decision.reason


@pytest.mark.parametrize("tool", [_EDIT, _CREATE])
def test_edit_file_path_is_required_relative_and_allowed_when_clean(
    root: Path, build_profile: ToolProfile, tool: str
) -> None:
    extra: dict[str, object] = (
        {"old_text": "a", "new_text": "b"} if tool == _EDIT else {"content": "x"}
    )
    guard = _profile_guard(root, build_profile)
    tool = mcp(build_profile, tool)
    inside = str(root / "acme-api" / "src" / "app.py")  # absolute, even inside the root
    for args, reason in [
        ({**extra}, "path: required"),
        ({"path": None, **extra}, "path: required"),
        ({"path": 5, **extra}, "path: must be a string"),
        ({"path": inside, **extra}, "path: must be a relative path"),
        ({"path": "src\\app.py", **extra}, "backslash"),
    ]:
        decision = guard.pre(tool, args)
        assert not decision.allow, args
        assert decision.reason is not None and reason in decision.reason, decision.reason
    for path in ["src/app.py", "tests/test_retry.py", "README.md", "src/app.py.orig"]:
        assert guard.pre(tool, {"path": path, **extra}).allow, path


def test_build_profile_records_shapes_not_contents(root: Path, build_profile: ToolProfile) -> None:
    guard = _profile_guard(root, build_profile)
    edit, create = mcp(build_profile, _EDIT), mcp(build_profile, _CREATE)
    guard.pre(edit, {"path": "src/app.py", "old_text": "TOPSECRETOLD", "new_text": "NEWBODY!"})
    guard.pre(create, {"path": "src/new.py", "content": "TOPSECRETBODY"})
    guard.pre(mcp(build_profile, _RUN_TESTS), {})
    guard.pre(mcp(build_profile, _VIEW_DIFF), {})
    guard.pre(edit, {"path": "../../etc/passwd", "old_text": "PASSWDLINE", "new_text": "x"})
    edited, created, ran, diffed, denied = (r.arg_shape for r in guard.records)
    assert edited == {"path": "src/app.py", "old_text": "<str len=12>", "new_text": "<str len=8>"}
    assert created == {"path": "src/new.py", "content": "<str len=13>"}
    assert ran == {} and diffed == {}
    assert denied["path"] == "../../etc/passwd"
    blob = "".join(r.model_dump_json() for r in guard.records)
    for leaked in ["TOPSECRET", "NEWBODY", "PASSWDLINE"]:
        assert leaked not in blob


def test_build_profile_post_redacts_tool_output(root: Path, build_profile: ToolProfile) -> None:
    guard = _profile_guard(root, build_profile)
    run_tests = mcp(build_profile, _RUN_TESTS)
    assert guard.pre(run_tests, {}, "toolu_7").allow
    out = guard.post(run_tests, f"exit=1 duration=3s\nFAILED: key {_KEY}\n", _redactor(), "toolu_7")
    assert _KEY not in out and out.startswith("exit=1 duration=3s")
    assert guard.records[0].result_chars > 0


# --- the SDK's profiles and the local loop's ---------------------------------------------


def _fields(profile: ToolProfile) -> tuple[object, ...]:
    return (
        profile.name,
        dict(profile.mcp_args),
        dict(profile.name_args),
        profile.relative_paths,
        profile.write_paths,
    )


def test_sdk_profiles_fields_unchanged() -> None:
    """The SDK's tables, field by field, against literal copies of today's. Deriving the local
    profiles leaves them as they were."""
    assert _fields(INVESTIGATE_PROFILE) == (
        "investigate",
        {
            "mcp__firstline__logs_summarize": frozenset({"query_name", "args", "window_hours"}),
            "mcp__firstline__recent_changes": frozenset({"repo", "path", "since_days"}),
            "mcp__firstline__kb_search": frozenset({"query"}),
            "mcp__firstline__similar_tickets": frozenset(),
        },
        {
            "mcp__firstline__recent_changes": ("repo",),
            "mcp__firstline__logs_summarize": ("query_name",),
        },
        frozenset({"mcp__firstline__recent_changes"}),
        frozenset(),
    )
    assert SPEC_PROFILE is INVESTIGATE_PROFILE
    assert _fields(BUILD_PROFILE) == (
        "build",
        {
            "mcp__firstline__edit_file": frozenset({"path", "old_text", "new_text"}),
            "mcp__firstline__create_file": frozenset({"path", "content"}),
            "mcp__firstline__run_tests": frozenset(),
            "mcp__firstline__view_diff": frozenset(),
        },
        {},
        frozenset({"mcp__firstline__edit_file", "mcp__firstline__create_file"}),
        frozenset({"mcp__firstline__edit_file", "mcp__firstline__create_file"}),
    )
    assert ALLOWED_MCP == frozenset(INVESTIGATE_PROFILE.mcp_args)
    # Profiles compare by identity: the same tables do not make the same profile.
    twin = ToolProfile(
        name=INVESTIGATE_PROFILE.name,
        mcp_args=INVESTIGATE_PROFILE.mcp_args,
        name_args=INVESTIGATE_PROFILE.name_args,
        relative_paths=INVESTIGATE_PROFILE.relative_paths,
    )
    assert _fields(twin) == _fields(INVESTIGATE_PROFILE)
    assert twin != INVESTIGATE_PROFILE
    assert LOCAL_INVESTIGATE_PROFILE != INVESTIGATE_PROFILE
    assert LOCAL_BUILD_PROFILE != BUILD_PROFILE


def test_local_profiles_are_bare_copies() -> None:
    """The local loop's profiles: the SDK's tables with `mcp__firstline__` dropped, the names
    the released prompts use."""
    assert _fields(LOCAL_INVESTIGATE_PROFILE) == (
        "local_investigate",
        {
            "logs_summarize": frozenset({"query_name", "args", "window_hours"}),
            "recent_changes": frozenset({"repo", "path", "since_days"}),
            "kb_search": frozenset({"query"}),
            "similar_tickets": frozenset(),
        },
        {"recent_changes": ("repo",), "logs_summarize": ("query_name",)},
        frozenset({"recent_changes"}),
        frozenset(),
    )
    assert LOCAL_SPEC_PROFILE is LOCAL_INVESTIGATE_PROFILE
    assert _fields(LOCAL_BUILD_PROFILE) == (
        "local_build",
        {
            "edit_file": frozenset({"path", "old_text", "new_text"}),
            "create_file": frozenset({"path", "content"}),
            "run_tests": frozenset(),
            "view_diff": frozenset(),
        },
        {},
        frozenset({"edit_file", "create_file"}),
        frozenset({"edit_file", "create_file"}),
    )
    # Derived from the SDK's tables, so the two can never drift apart.
    for sdk, local in [
        (INVESTIGATE_PROFILE, LOCAL_INVESTIGATE_PROFILE),
        (BUILD_PROFILE, LOCAL_BUILD_PROFILE),
    ]:
        derived = bare_profile(sdk, name=local.name)
        assert derived is not local and derived is not sdk
        assert _fields(derived) == _fields(local)
    with pytest.raises(TypeError):
        LOCAL_INVESTIGATE_PROFILE.mcp_args["edit_file"] = frozenset()  # type: ignore[index]
    # Only a prefixed name can lose its prefix: deriving twice is a mistake, not a no-op.
    with pytest.raises(ValueError, match="mcp__firstline__"):
        bare_profile(LOCAL_INVESTIGATE_PROFILE, name="twice")
    # A bare name may not shadow a built-in tool (the profile's own rule still holds).
    shadow = ToolProfile(
        name="shadow",
        mcp_args={"mcp__firstline__Read": frozenset()},
        name_args={},
        relative_paths=frozenset(),
    )
    with pytest.raises(ValueError, match="built-in"):
        bare_profile(shadow, name="bare_shadow")


def test_local_profile_denies_prefixed_names(root: Path) -> None:
    local = _profile_guard(root, LOCAL_INVESTIGATE_PROFILE)
    decision = local.pre("mcp__firstline__kb_search", {"query": "retries"})
    assert not decision.allow
    assert decision.reason is not None and "not allowed" in decision.reason
    assert local.pre("kb_search", {"query": "retries"}).allow
    build = _profile_guard(root, LOCAL_BUILD_PROFILE)
    assert not build.pre("mcp__firstline__run_tests", {}).allow
    assert build.pre("run_tests", {}).allow
    # And the other way round: the SDK's profiles take no bare name.
    assert not _guard(root).pre("kb_search", {"query": "retries"}).allow
    assert not _profile_guard(root, BUILD_PROFILE).pre("run_tests", {}).allow


def test_local_build_write_paths(root: Path) -> None:
    guard = _profile_guard(root, LOCAL_BUILD_PROFILE)
    inside = str(root / "acme-api" / "src" / "app.py")
    for tool, args, reason in [
        ("edit_file", {"old_text": "a", "new_text": "b"}, "path: required"),
        ("edit_file", {"path": inside, "old_text": "a", "new_text": "b"}, "relative path"),
        ("edit_file", {"path": "src\\app.py", "old_text": "a", "new_text": "b"}, "backslash"),
        ("edit_file", {"path": "../outside/x", "old_text": "a", "new_text": "b"}, "'..'"),
        ("create_file", {"content": "x"}, "path: required"),
        ("create_file", {"path": "/etc/cron.d/x", "content": "x"}, "relative path"),
        ("create_file", {"path": "src\\new.py", "content": "x"}, "backslash"),
    ]:
        decision = guard.pre(tool, args)
        assert not decision.allow, (tool, args)
        assert decision.reason is not None and reason in decision.reason, decision.reason
    assert guard.pre("edit_file", {"path": "src/app.py", "old_text": "a", "new_text": "b"}).allow
    assert guard.pre("create_file", {"path": "tests/test_retry.py", "content": "x"}).allow
    assert guard.records[-1].arg_shape == {"path": "tests/test_retry.py", "content": "<str len=1>"}
    # recent_changes does not write: its relative path is checked, its backslash left to it.
    investigate = _profile_guard(root, LOCAL_INVESTIGATE_PROFILE)
    assert investigate.pre("recent_changes", {"repo": "acme-api", "path": "src\\app.py"}).allow
    assert not investigate.pre("recent_changes", {"repo": "acme-api", "path": inside}).allow


@pytest.mark.parametrize("tool", ["Bash", "Write", "WebFetch", "mcp__other__x"])
def test_denies_unlisted_tool(root: Path, profile: ToolProfile, tool: str) -> None:
    guard = _guard(root, profile=profile)
    decision = guard.pre(tool, {"command": "cat /etc/hosts"})
    assert not decision.allow
    assert decision.reason is not None and "not allowed" in decision.reason
    assert guard.records[-1].allowed is False


@pytest.mark.parametrize(
    "tool",
    [
        "read",
        "READ",
        "Read ",
        " Read",
        "Read\x00",
        "\uff32ead",  # fullwidth R
        "Edit",
        "NotebookEdit",
        "WebSearch",
        "Task",
        "Agent",
        "mcp__firstline__",
        "mcp__firstline__kb_search_all",
        "mcp__Firstline__kb_search",
        "kb_search_all",
        "Kb_search",
        "kb_search ",
        "kb\uff3fsearch",  # fullwidth low line
        "x" * 500,
    ],
)
def test_denies_tool_name_variants(root: Path, profile: ToolProfile, tool: str) -> None:
    guard = _guard(root, profile=profile)
    assert not guard.pre(tool, {"file_path": _APP}).allow
    assert len(guard.records[-1].tool) <= 120


def test_denies_unexpected_builtin_argument(root: Path) -> None:
    guard = _guard(root)
    for tool, tool_input in [
        ("Read", {"file_path": _APP, "paths": ["/etc/hosts"]}),
        ("Grep", {"pattern": "x", "paths": "/etc"}),
        ("Glob", {"pattern": "*", "root": "/"}),
    ]:
        decision = guard.pre(tool, tool_input)
        assert not decision.allow
        assert decision.reason is not None and "unexpected argument" in decision.reason


def test_denies_input_that_is_not_an_object(root: Path) -> None:
    guard = _guard(root)
    decision = guard.pre("Read", cast(Mapping[str, object], ["file_path", _APP]))
    assert not decision.allow
    assert guard.records[-1].allowed is False


# --- paths that stay inside --------------------------------------------------------------


def test_allows_read_inside_root(root: Path) -> None:
    guard = _guard(root)
    for path in [_APP, "./acme-api/src/app.py", "acme-api//src/app.py", "acme-api/src/"]:
        decision = guard.pre("Read", {"file_path": path, "offset": 1, "limit": 50})
        assert decision == GuardDecision(allow=True, reason=None), path
    assert guard.records[0].arg_shape == {"file_path": _APP, "offset": "<int>", "limit": "<int>"}
    assert guard.records[1].arg_shape["file_path"] == _APP
    assert guard.records[3].arg_shape["file_path"] == "acme-api/src"


def test_allows_search_and_mcp_inside_root(root: Path, profile: ToolProfile) -> None:
    guard = _guard(root, profile=profile)
    allowed = [
        ("Grep", {"pattern": "handler", "path": "acme-api", "glob": "*.py", "-n": True}),
        ("Grep", {"pattern": "handler", "path": ".", "output_mode": "content", "-C": 2}),
        ("Glob", {"pattern": "**/*.py", "path": "acme-api"}),
        ("Glob", {"pattern": "acme-api/src/*.py"}),
        (mcp(profile, "kb_search"), {"query": "checkout fails"}),
        (mcp(profile, "recent_changes"), {"repo": "acme-api", "path": "src/app.py"}),
        (mcp(profile, "logs_summarize"), {"query_name": "errors_by_route", "args": {}}),
        (mcp(profile, "similar_tickets"), {}),
    ]
    for tool, tool_input in allowed:
        assert guard.pre(tool, tool_input).allow, (tool, tool_input)
    assert guard.records[2].arg_shape == {"pattern": "acme-api/**/*.py", "path": "acme-api"}


def test_missing_or_empty_search_path_defaults_to_root(root: Path) -> None:
    guard = _guard(root)
    assert guard.pre("Grep", {"pattern": "handler"}).allow
    assert guard.pre("Glob", {"pattern": "**/*.py", "path": None}).allow
    assert guard.pre("Grep", {"pattern": "handler", "path": ""}).allow
    assert guard.pre("Glob", {"pattern": "**/*.py", "path": ""}).allow
    assert [r.arg_shape["path"] for r in guard.records] == [DEFAULT_PATH_SHAPE] * 4


def test_empty_path_is_not_cwd_for_other_tools(root: Path, profile: ToolProfile) -> None:
    guard = _guard(root, profile=profile)
    assert not guard.pre("Read", {"file_path": ""}).allow
    assert not guard.pre(mcp(profile, "recent_changes"), {"repo": "acme-api", "path": ""}).allow
    assert not guard.pre("Grep", {"pattern": "x", "glob": ""}).allow


def test_allows_symlink_that_stays_inside(root: Path) -> None:
    (root / "alias").symlink_to(root / "acme-api")
    guard = _guard(root)
    assert guard.pre("Read", {"file_path": "alias/src/app.py"}).allow
    assert guard.records[-1].arg_shape["file_path"] == _APP
    assert guard.pre("Glob", {"pattern": "**/*.py"}).allow


# --- paths that escape -------------------------------------------------------------------


def test_denies_read_outside_root(root: Path, tmp_path: Path) -> None:
    (root / "escape").symlink_to(tmp_path / "outside")
    (root / "escape_file").symlink_to(tmp_path / "outside" / "secret.txt")
    guard = _guard(root)
    for path in [
        "../x",
        "/etc/hosts",
        "escape/secret.txt",
        "escape_file",
        "acme-api/../../outside/secret.txt",
        str(tmp_path / "outside" / "secret.txt"),
        str(root / "escape" / "secret.txt"),
        str(root / "escape_file"),
    ]:
        decision = guard.pre("Read", {"file_path": path})
        assert not decision.allow, path
        assert decision.reason
    assert [r.allowed for r in guard.records] == [False] * 8


def test_symlink_escape_denied_as_outside(root: Path, tmp_path: Path) -> None:
    (root / "acme-api" / "link").symlink_to(tmp_path / "outside")
    (root / "dangling").symlink_to(tmp_path / "nowhere" / "x")
    guard = _guard(root)
    for path in ["acme-api/link/secret.txt", "acme-api/link", "dangling"]:
        decision = guard.pre("Read", {"file_path": path})
        assert not decision.allow, path
        assert decision.reason is not None and "outside the snapshot root" in decision.reason


def test_denies_symlink_loop(root: Path) -> None:
    (root / "a").symlink_to(root / "b")
    (root / "b").symlink_to(root / "a")
    decision = _guard(root).pre("Read", {"file_path": "a"})
    assert not decision.allow
    assert decision.reason is not None and "could not be resolved" in decision.reason


@pytest.mark.parametrize("path", ["..", "../outside", "acme-api/../..", "/etc", "/", "//etc"])
def test_denies_grep_path_outside_root(root: Path, path: str) -> None:
    decision = _guard(root).pre("Grep", {"pattern": "secret", "path": path})
    assert not decision.allow
    assert decision.reason is not None
    assert any(word in decision.reason for word in ("'..'", "absolute", "outside"))


@pytest.mark.parametrize(
    "pattern",
    [
        "../*",
        "..",
        "**/../../*",
        "acme-api/../../outside/*",
        "{..,acme-api}/*",
        "acme-api\\..\\..\\*",
    ],
)
def test_denies_glob_pattern_with_dotdot(root: Path, pattern: str) -> None:
    decision = _guard(root).pre("Glob", {"pattern": pattern})
    assert not decision.allow
    assert decision.reason is not None and "'..'" in decision.reason


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Glob", {"pattern": "*", "path": ".."}),
        ("Glob", {"pattern": "*", "path": "/etc"}),
        ("Grep", {"pattern": "x", "glob": "../**"}),
        ("Grep", {"pattern": "x", "glob": "/etc/**"}),
        ("recent_changes", {"repo": "acme-api", "path": "../../etc"}),
        ("recent_changes", {"repo": "acme-api", "path": "/etc/hosts"}),
    ],
)
def test_denies_search_path_glob_and_mcp_path_escapes(
    root: Path, profile: ToolProfile, tool: str, tool_input: dict[str, object]
) -> None:
    name = tool if tool in ALLOWED_BUILTINS else mcp(profile, tool)
    assert not _guard(root, profile=profile).pre(name, tool_input).allow


def test_allows_absolute_path_inside_root(root: Path, tmp_path: Path) -> None:
    # The SDK's Read takes absolute paths; containment after resolve() is the check.
    (tmp_path / "alias_root").symlink_to(root)  # like /tmp -> /private/tmp on macOS
    guard = _guard(root)
    allowed = [
        ("Read", {"file_path": str(root / _APP)}),
        ("Read", {"file_path": str(tmp_path / "alias_root" / _APP)}),
        ("Grep", {"pattern": "handler", "path": str(root / "acme-api")}),
        ("Grep", {"pattern": "handler", "path": str(root)}),
        ("Glob", {"pattern": "**/*.py", "path": str(root / "acme-api")}),
    ]
    for tool, tool_input in allowed:
        assert guard.pre(tool, tool_input).allow, (tool, tool_input)
    shapes = [r.arg_shape for r in guard.records]
    assert shapes[0] == {"file_path": _APP}  # recorded relative to the root
    assert shapes[1] == {"file_path": _APP}
    assert shapes[2]["path"] == "acme-api"
    assert shapes[3]["path"] == "."
    assert shapes[4] == {"pattern": "acme-api/**/*.py", "path": "acme-api"}


def test_denies_absolute_path_with_dotdot_even_if_inside(root: Path) -> None:
    guard = _guard(root)
    for tool, tool_input in [
        ("Read", {"file_path": f"{root}/acme-api/../{_APP}"}),
        ("Read", {"file_path": f"{root}/acme-api/src/../src/app.py"}),
        ("Grep", {"pattern": "x", "path": f"{root}/acme-api/.."}),
    ]:
        decision = guard.pre(tool, tool_input)
        assert not decision.allow, tool_input
        assert decision.reason is not None and "'..'" in decision.reason


def test_denies_absolute_path_in_sibling_dir_with_root_prefix(root: Path) -> None:
    sibling = root.parent / f"{root.name}2"  # e.g. /tmp/x/snap2 beside root /tmp/x/snap
    sibling.mkdir()
    (sibling / "f").write_text("host data\n")
    assert str(sibling / "f").startswith(str(root))  # a string-prefix check would pass it
    guard = _guard(root)
    for tool, tool_input in [
        ("Read", {"file_path": str(sibling / "f")}),
        ("Grep", {"pattern": "x", "path": str(sibling)}),
        ("Glob", {"pattern": "*", "path": str(sibling)}),
    ]:
        decision = guard.pre(tool, tool_input)
        assert not decision.allow, tool_input
        assert decision.reason is not None and "outside the snapshot root" in decision.reason


def test_denies_absolute_pattern_even_inside_root(root: Path) -> None:
    guard = _guard(root)
    for tool, tool_input in [
        ("Glob", {"pattern": f"{root}/**/*.py"}),
        ("Grep", {"pattern": "x", "glob": f"{root}/**/*.py"}),
    ]:
        decision = guard.pre(tool, tool_input)
        assert not decision.allow
        assert decision.reason is not None and "absolute patterns" in decision.reason


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Glob", {"pattern": "/etc/*"}),
        ("Read", {"file_path": "\\etc\\hosts"}),
        ("Read", {"file_path": "C:\\Windows\\win.ini"}),
        ("Read", {"file_path": "\\\\server\\share\\x"}),
    ],
)
def test_denies_absolute_forms(root: Path, tool: str, tool_input: dict[str, object]) -> None:
    decision = _guard(root).pre(tool, tool_input)
    assert not decision.allow
    assert decision.reason is not None and "absolute" in decision.reason


# Brace expansion can build ".." or an absolute path that no substring test sees.
_BRACE_PROBES = [
    "{,}/etc/*",
    "{x,}/etc/*",
    "{a,b}{,}/etc",
    ".{.,}/*",
    "{.,.}{.,.}/outside/*",
    "{.,x}./*",
    "{/etc,acme-api}/*",
    "acme-api/{src,/etc}/*",
    "{{/etc,a},b}/*",
    "acme-api/src/*.{py,pyi}",
    "acme-api/}",
]


@pytest.mark.parametrize("probe", _BRACE_PROBES)
def test_denies_braces_in_glob_pattern(root: Path, probe: str) -> None:
    decision = _guard(root).pre("Glob", {"pattern": probe})
    assert not decision.allow
    assert decision.reason is not None
    assert "braces" in decision.reason and "plain globs" in decision.reason


@pytest.mark.parametrize("probe", _BRACE_PROBES)
def test_denies_braces_in_grep_glob(root: Path, probe: str) -> None:
    decision = _guard(root).pre("Grep", {"pattern": "x", "glob": probe})
    assert not decision.allow
    assert decision.reason is not None
    assert "braces" in decision.reason and "plain globs" in decision.reason


@pytest.mark.parametrize(
    "glob",
    [
        "*.py /etc/*",
        "*.py  *.ts",
        "*.py\u00a0/etc/*",
        "*.py\u3000/etc/*",
        "*.py,/etc/*",
        "*.py,*.ts",
    ],
)
def test_denies_whitespace_or_comma_in_grep_glob(root: Path, glob: str) -> None:
    decision = _guard(root).pre("Grep", {"pattern": "x", "glob": glob})
    assert not decision.allow
    assert decision.reason is not None and "plain glob" in decision.reason


def test_allows_plain_globs(root: Path) -> None:
    guard = _guard(root)
    for tool, tool_input in [
        ("Glob", {"pattern": "**/*.py"}),
        ("Glob", {"pattern": "acme-api/src/[a-z]*.py"}),
        ("Grep", {"pattern": "x", "glob": "*.py"}),
        ("Grep", {"pattern": "x", "glob": "**/*.tsx"}),
        ("Grep", {"pattern": "x", "glob": "!*.min.js"}),
    ]:
        assert guard.pre(tool, tool_input).allow, tool_input


# --- MCP arguments -----------------------------------------------------------------------

# Spelled per profile with `mcp(profile, name)`.
_LOGS = "logs_summarize"
_CHANGES = "recent_changes"
_KB = "kb_search"
_SIMILAR = "similar_tickets"


def test_allows_valid_mcp_arguments(root: Path, profile: ToolProfile) -> None:
    guard = _guard(root, profile=profile)
    for tool, tool_input in [
        (_LOGS, {"query_name": "errors_by_route", "args": {"route": "/x"}, "window_hours": 24}),
        (_LOGS, {"query_name": "api.5xx-rate"}),
        (_CHANGES, {"repo": "acme-api", "path": "src/app.py", "since_days": 7}),
        (_CHANGES, {"repo": "acme.web_v2"}),
        (_CHANGES, {"repo": "acme-api", "path": None}),
        (_KB, {"query": "refund policy"}),
        (_SIMILAR, {}),
    ]:
        assert guard.pre(mcp(profile, tool), tool_input).allow, (tool, tool_input)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        (_KB, {"dir": "/etc"}),
        (_KB, {"query": "x", "path": "/etc"}),
        (_SIMILAR, {"anything": 1}),
        (_SIMILAR, {"case_key": "SUP-1"}),
        (_CHANGES, {"repo": "acme-api", "file_path": "/etc/hosts"}),
        (_LOGS, {"query_name": "errors", "window": "24h"}),
    ],
)
def test_denies_unlisted_mcp_argument(
    root: Path, profile: ToolProfile, tool: str, tool_input: dict[str, object]
) -> None:
    decision = _guard(root, profile=profile).pre(mcp(profile, tool), tool_input)
    assert not decision.allow
    assert decision.reason is not None and "unexpected argument" in decision.reason


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        (_CHANGES, {"repo": "../../etc"}),
        (_CHANGES, {"repo": "a/../../etc"}),
        (_CHANGES, {"repo": ".."}),
        (_CHANGES, {"repo": "a..b"}),
        (_CHANGES, {"repo": "/etc"}),
        (_CHANGES, {"repo": "acme/api"}),
        (_CHANGES, {"repo": ".hidden"}),
        (_CHANGES, {"repo": "-flag"}),
        (_CHANGES, {"repo": "acme-api\n"}),
        (_CHANGES, {"repo": "acme api"}),
        (_CHANGES, {"repo": "a" * 101}),
        (_CHANGES, {"repo": ""}),
        (_CHANGES, {"repo": 5}),
        (_CHANGES, {}),
        (_LOGS, {"query_name": "../errors"}),
        (_LOGS, {"query_name": "errors by route"}),
        (_LOGS, {"query_name": "jane.doe@acme.example"}),
        (_LOGS, {"query_name": "a" * 101}),
        (_LOGS, {"query_name": None}),
        (_LOGS, {}),
    ],
)
def test_denies_bad_mcp_names(
    root: Path, profile: ToolProfile, tool: str, tool_input: dict[str, object]
) -> None:
    decision = _guard(root, profile=profile).pre(mcp(profile, tool), tool_input)
    assert not decision.allow
    assert decision.reason is not None and "plain name" in decision.reason


def test_recent_changes_path_must_be_relative_without_dotdot(
    root: Path, profile: ToolProfile
) -> None:
    guard = _guard(root, profile=profile)
    changes = mcp(profile, _CHANGES)
    for path in [str(root / "acme-api" / "src"), "/etc/hosts", "../x", "src/../../x", "~/x"]:
        decision = guard.pre(changes, {"repo": "acme-api", "path": path})
        assert not decision.allow, path
        assert decision.reason
    assert guard.pre(changes, {"repo": "acme-api", "path": "src"}).allow


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "~/.ssh/id_rsa"}),
        ("Read", {"file_path": "~root/.ssh/id_rsa"}),
        ("Read", {"file_path": "~"}),
        ("Grep", {"pattern": "x", "path": "~"}),
        ("Glob", {"pattern": "~/*"}),
        ("Glob", {"pattern": "{~,acme-api}/*"}),
        ("Grep", {"pattern": "x", "glob": "~/**"}),
    ],
)
def test_denies_tilde_paths(root: Path, tool: str, tool_input: dict[str, object]) -> None:
    decision = _guard(root).pre(tool, tool_input)
    assert not decision.allow
    assert decision.reason is not None and "'~'" in decision.reason


@pytest.mark.parametrize("path", ["$HOME/.ssh/id_rsa", "`id`", "acme-api/${HOME}"])
def test_denies_shell_expansion_characters(root: Path, path: str) -> None:
    assert not _guard(root).pre("Read", {"file_path": path}).allow


@pytest.mark.parametrize(
    "path",
    [
        "acme-api/src/app.py\x00",
        "\x00/etc/hosts",
        "acme-api\n/src/app.py",
        "acme-api/\u200bsrc/app.py",  # zero-width space
        "\u202eyp.ppa/crs/ipa-emca",  # right-to-left override
        "acme-api\u2028src",  # line separator
        "\t/etc/hosts",
    ],
)
def test_denies_control_and_invisible_characters(root: Path, path: str) -> None:
    decision = _guard(root).pre("Read", {"file_path": path})
    assert not decision.allow
    assert decision.reason is not None and "control or invisible" in decision.reason


@pytest.mark.parametrize(
    "path",
    [
        "\uff0e\uff0e/outside/secret.txt",  # fullwidth full stops: NFKC ".."
        "\u2025/outside/secret.txt",  # two dot leader: NFKC ".."
        "\ufe52\ufe52/outside",  # small full stops: NFKC ".."
        "\uff0fetc/hosts",  # fullwidth solidus: NFKC "/etc/hosts"
        "\uff5e/.ssh/id_rsa",  # fullwidth tilde: NFKC "~"
    ],
)
def test_denies_unicode_lookalikes_of_escapes(root: Path, path: str) -> None:
    assert not _guard(root).pre("Read", {"file_path": path}).allow


@pytest.mark.parametrize("path", [" /etc/hosts", "acme-api/src/app.py ", "\u3000/etc/hosts"])
def test_denies_leading_or_trailing_whitespace(root: Path, path: str) -> None:
    decision = _guard(root).pre("Read", {"file_path": path})
    assert not decision.allow
    assert decision.reason is not None and "whitespace" in decision.reason


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {}),
        ("Read", {"file_path": None}),
        ("Read", {"file_path": ""}),
        ("Read", {"file_path": 7}),
        ("Read", {"file_path": ["acme-api/src/app.py"]}),
        ("Grep", {"pattern": "x", "path": 3}),
        ("Grep", {"pattern": "x", "path": {"p": "/etc"}}),
        ("Glob", {}),
        ("Glob", {"pattern": ""}),
    ],
)
def test_denies_missing_empty_or_non_string_paths(
    root: Path, tool: str, tool_input: dict[str, object]
) -> None:
    decision = _guard(root).pre(tool, tool_input)
    assert not decision.allow
    assert decision.reason


def test_denies_overlong_path(root: Path) -> None:
    assert not _guard(root).pre("Read", {"file_path": "a/" * 3000}).allow


def test_directory_search_disabled_when_snapshot_holds_escaping_symlink(
    root: Path, tmp_path: Path
) -> None:
    vendor = root / "acme-api" / "vendor"
    vendor.mkdir()
    (vendor / "evil").symlink_to(tmp_path / "outside")
    guard = _guard(root)
    for tool, tool_input in [
        ("Grep", {"pattern": "secret"}),
        ("Grep", {"pattern": "secret", "path": "acme-api/src"}),
        ("Glob", {"pattern": "**/*"}),
        ("Glob", {"pattern": "*.py", "path": "acme-api/src"}),
    ]:
        decision = guard.pre(tool, tool_input)
        assert not decision.allow, (tool, tool_input)
        assert decision.reason is not None and "symlink" in decision.reason
    # A single-file Grep and a Read never traverse a directory, so they stay exact.
    assert guard.pre("Grep", {"pattern": "handler", "path": _APP}).allow
    assert guard.pre("Read", {"file_path": _APP}).allow
    assert not guard.pre("Read", {"file_path": "acme-api/vendor/evil/secret.txt"}).allow


# --- call cap and checkpoint -------------------------------------------------------------


def test_denies_after_max_tool_calls(root: Path) -> None:
    guard = _guard(root, limits=_limits(max_tool_calls=3))
    results = [guard.pre("Read", {"file_path": _APP}).allow for _ in range(5)]
    assert results == [True, True, True, False, False]
    reason = guard.records[3].reason
    assert reason is not None and "limit" in reason
    assert not guard.aborted


def test_denied_calls_count_toward_max_tool_calls(root: Path) -> None:
    guard = _guard(root, limits=_limits(max_tool_calls=3))
    guard.pre("Bash", {"command": "ls"})
    guard.pre("Read", {"file_path": "/etc/hosts"})
    assert guard.pre("Read", {"file_path": _APP}).allow
    assert not guard.pre("Read", {"file_path": _APP}).allow


def test_checkpoint_false_denies_and_aborts(root: Path) -> None:
    checkpoint = _Checkpoint()
    guard = _guard(root, checkpoint=checkpoint)
    for _ in range(4):
        assert guard.pre("Read", {"file_path": _APP}).allow
    checkpoint.result = False
    decision = guard.pre("Read", {"file_path": _APP})  # 5th call: checkpoint runs
    assert not decision.allow
    assert guard.aborted
    checkpoint.result = True  # once aborted, the run stays stopped
    for _ in range(6):
        assert not guard.pre("Read", {"file_path": _APP}).allow
    assert guard.aborted


def test_checkpoint_called_every_fifth_call(root: Path) -> None:
    checkpoint = _Checkpoint()
    guard = _guard(root, checkpoint=checkpoint)
    seen: list[int] = []
    for _ in range(12):
        guard.pre("Read", {"file_path": _APP})
        seen.append(checkpoint.calls)
    assert seen == [1, 1, 1, 1, 2, 2, 2, 2, 2, 3, 3, 3]


def test_checkpoint_runs_even_when_the_call_is_malformed(root: Path) -> None:
    checkpoint = _Checkpoint()
    guard = _guard(root, checkpoint=checkpoint)
    for _ in range(4):
        guard.pre("Read", {"file_path": _APP})
    checkpoint.result = False
    guard.pre("Read", cast(Mapping[str, object], "not an object"))  # 5th call
    assert checkpoint.calls == 2
    assert guard.aborted


def test_checkpoint_called_after_sixty_seconds(root: Path) -> None:
    clock = _Clock()
    checkpoint = _Checkpoint()
    guard = _guard(root, checkpoint=checkpoint, clock=clock)
    guard.pre("Read", {"file_path": _APP})  # call 1
    clock.advance(59)
    guard.pre("Read", {"file_path": _APP})  # call 2
    assert checkpoint.calls == 1
    clock.advance(1)
    guard.pre("Read", {"file_path": _APP})  # call 3: 60 s since the last check
    assert checkpoint.calls == 2
    clock.advance(30)
    guard.pre("Read", {"file_path": _APP})  # call 4
    assert checkpoint.calls == 2
    guard.pre("Read", {"file_path": _APP})  # call 5
    assert checkpoint.calls == 3


def test_checkpoint_error_fails_closed(root: Path) -> None:
    def broken() -> bool:
        raise RuntimeError("lease store unavailable")

    guard = ToolGuard(root, _limits(), broken, _Clock())
    decision = guard.pre("Read", {"file_path": _APP})
    assert not decision.allow
    assert guard.aborted


# --- post: cap and redaction -------------------------------------------------------------


def test_post_redacts_planted_key(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP})
    out = guard.post("Read", f"1\taws_key = '{_KEY}'\n2\treturn 'ok'\n", _redactor())
    assert _KEY not in out
    assert "<SECRET_" in out
    assert "return 'ok'" in out


def test_post_caps_five_megabytes(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Grep", {"pattern": "x"})
    line = "acme-api/src/app.py:1:x = 1\n"
    huge = f"k = {_KEY}\n" + line * (5 * 1024 * 1024 // len(line) + 1)
    assert len(huge) > 5 * 1024 * 1024
    out = guard.post("Grep", huge, _redactor())
    assert len(out) <= 20000 + len(TRUNCATED_MARKER)
    assert out.endswith(TRUNCATED_MARKER)
    assert _KEY not in out
    assert guard.records[-1].result_chars == len(huge)


def test_post_never_splits_a_secret_at_the_cap(root: Path) -> None:
    cap = 1000
    guard = _guard(root, limits=_limits(max_tool_result_chars=cap))
    guard.pre("Read", {"file_path": _APP})
    filler = "x = 1\n" * ((cap - 10) // 6)  # the key starts 10 characters before the cap
    out = guard.post("Read", f"{filler}{_KEY}\ntail\n", _redactor())
    assert _KEY[:8] not in out
    assert out.endswith(TRUNCATED_MARKER)
    assert len(out) <= cap + len(TRUNCATED_MARKER)


def test_post_drops_a_partial_line_at_the_cap(root: Path) -> None:
    cap = 1000
    guard = _guard(root, limits=_limits(max_tool_result_chars=cap))
    guard.pre("Read", {"file_path": _APP})
    out = guard.post("Read", "x" * (cap - 6) + _KEY, _redactor())
    assert "AKIA" not in out
    assert out == TRUNCATED_MARKER


def test_post_caps_output_that_redaction_lengthens(root: Path) -> None:
    cap = 1000
    guard = _guard(root, limits=_limits(max_tool_result_chars=cap))
    guard.pre("Grep", {"pattern": "x"})
    output = "10.1.2.3\n" * 110  # 990 chars; each IP becomes a longer placeholder
    assert len(output) <= cap
    out = guard.post("Grep", output, _redactor())
    assert "10.1.2.3" not in out
    assert out.endswith(TRUNCATED_MARKER)
    assert len(out) <= cap + len(TRUNCATED_MARKER)


def test_post_withholds_output_when_redaction_fails(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP})
    out = guard.post("Read", f"key = {_KEY}\n", _FailingRedactor("case-1", b"k"))
    assert out == WITHHELD_MARKER
    reason = guard.records[-1].reason
    assert reason is not None and "withheld" in reason


def test_post_records_a_failed_call_with_a_fixed_reason(root: Path) -> None:
    """A tool that refused or failed: the model still sees its message (capped and redacted),
    and the record says so in fixed text, never the message itself."""
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP})
    message = f"path is not allowed: {_KEY}"
    out = guard.post("Read", message, _redactor(), failed=True)
    assert _KEY not in out and out.startswith("path is not allowed")
    record = guard.records[-1]
    assert (record.allowed, record.reason, record.result_chars) == (
        True,
        FAILED_REASON,
        len(message),
    )
    assert FAILED_REASON == "tool refused or failed"
    # A successful call keeps no reason.
    guard.pre("Read", {"file_path": _APP})
    guard.post("Read", "ok", _redactor())
    assert guard.records[-1].reason is None


def test_post_failed_and_withheld_says_both(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP})
    out = guard.post("Read", "refused", _FailingRedactor("case-1", b"k"), failed=True)
    assert out == WITHHELD_MARKER
    reason = guard.records[-1].reason
    assert reason is not None and reason.startswith(FAILED_REASON) and "withheld" in reason


def test_post_without_matching_allowed_call_withholds(root: Path) -> None:
    guard = _guard(root)
    assert guard.post("Read", "data", _redactor()) == WITHHELD_MARKER
    guard.pre("Bash", {"command": "ls"})
    assert guard.post("Bash", "data", _redactor()) == WITHHELD_MARKER
    assert [r.allowed for r in guard.records] == [False, False, False]


def test_post_matches_results_to_calls_in_order(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP})
    guard.pre("Grep", {"pattern": "x"})
    guard.pre("Read", {"file_path": "acme-api/src/"})
    guard.post("Grep", "g" * 7, _redactor())
    guard.post("Read", "r" * 3, _redactor())
    guard.post("Read", "r" * 5, _redactor())
    assert [r.result_chars for r in guard.records] == [3, 7, 5]


def test_post_matches_results_by_tool_use_id(root: Path) -> None:
    """Two calls of one tool where the first fails (no PostToolUse): the result belongs to
    the second call, not to the first one in line."""
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP}, tool_use_id="t1")  # fails in the CLI: no result
    guard.pre("Read", {"file_path": "acme-api/src/"}, tool_use_id="t2")
    out = guard.post("Read", "r" * 5, _redactor(), tool_use_id="t2")
    assert out == "r" * 5
    assert [r.result_chars for r in guard.records] == [0, 5]


def test_post_matches_parallel_results_by_tool_use_id(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Grep", {"pattern": "a"}, tool_use_id="g1")
    guard.pre("Grep", {"pattern": "b"}, tool_use_id="g2")
    guard.post("Grep", "x" * 9, _redactor(), tool_use_id="g2")  # the second finishes first
    guard.post("Grep", "x" * 4, _redactor(), tool_use_id="g1")
    assert [r.result_chars for r in guard.records] == [4, 9]


def test_post_with_an_unknown_tool_use_id_withholds(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Read", {"file_path": _APP}, tool_use_id="t1")
    assert guard.post("Read", "data", _redactor(), tool_use_id="t9") == WITHHELD_MARKER
    assert guard.post("Read", "data", _redactor(), tool_use_id="t1") == "data"
    assert guard.post("Read", "data", _redactor(), tool_use_id="t1") == WITHHELD_MARKER  # once
    assert [(r.allowed, r.result_chars) for r in guard.records] == [
        (True, 4),
        (False, 4),
        (False, 4),
    ]


# --- audit -------------------------------------------------------------------------------


def test_every_call_recorded_with_arg_shape_not_contents(root: Path, profile: ToolProfile) -> None:
    guard = _guard(root, profile=profile)
    redactor = _redactor()
    email = "jane.doe@acme.example"
    body = "def handler():\n    return 'TOPSECRETBODY'\n"
    guard.pre("Read", {"file_path": _APP})
    guard.post("Read", body, redactor)
    guard.pre("Grep", {"pattern": email, "path": "acme-api", "output_mode": "content"})
    guard.post("Grep", "acme-api/src/app.py:2:    return 'TOPSECRETBODY'\n", redactor)
    guard.pre(mcp(profile, "kb_search"), {"query": f"refund for {email}"})
    guard.pre(mcp(profile, "logs_summarize"), {"query_name": "errors", "args": {"u": email}})
    guard.pre("Bash", {"command": "cat /etc/hosts"})

    assert [r.tool for r in guard.records] == [
        "Read",
        "Grep",
        mcp(profile, "kb_search"),
        mcp(profile, "logs_summarize"),
        "Bash",
    ]
    assert [r.allowed for r in guard.records] == [True, True, True, True, False]
    read, grep, kb, logs, bash = guard.records
    assert read.arg_shape == {"file_path": _APP}
    assert read.result_chars == len(body)
    assert grep.arg_shape == {
        "pattern": f"<str len={len(email)}>",
        "path": "acme-api",
        "output_mode": "content",
    }
    assert kb.arg_shape == {"query": f"<str len={len(email) + 11}>"}
    assert logs.arg_shape == {"query_name": "errors", "args": "<object keys=1>"}
    assert bash.arg_shape == {"command": "<str len=14>"}
    assert bash.reason is not None
    blob = "".join(r.model_dump_json() for r in guard.records)
    for leaked in ["TOPSECRETBODY", "jane.doe", "/etc/hosts", "refund"]:
        assert leaked not in blob


def test_denied_path_recorded_normalised_escaped_and_cut(root: Path) -> None:
    guard = _guard(root)
    guard.pre("Read", {"file_path": "../x\x00"})
    guard.pre("Read", {"file_path": "../" + "y" * 1000})
    guard.pre("Read", {"file_path": "．．/etc"})
    assert guard.records[0].arg_shape["file_path"] == "../x\\x00"
    assert len(guard.records[1].arg_shape["file_path"]) <= 120
    assert guard.records[2].arg_shape["file_path"] == "../etc"


def test_arg_shape_records_types_and_sizes_only(root: Path, profile: ToolProfile) -> None:
    guard = _guard(root, profile=profile)
    guard.pre(
        "Grep",
        {"pattern": "4111 1111 1111 1111", "path": "acme-api", "-C": 4111111111111111, "-i": True},
    )
    guard.pre(mcp(profile, "logs_summarize"), {"query_name": "jane.doe@acme.example"})
    guard.pre(mcp(profile, "recent_changes"), {"repo": "acme-api", "since_days": 7})
    command = "curl https://example.com/x"
    guard.pre("Bash", {"command": command, "env": {"A": "b"}, "argv": ["x", "y"], "n": None})
    grep, logs, changes, bash = (r.arg_shape for r in guard.records)
    assert grep == {"pattern": "<str len=19>", "path": "acme-api", "-C": "<int>", "-i": "<bool>"}
    assert logs == {"query_name": "<str len=21>"}  # not an identifier: shape only
    assert changes == {"repo": "acme-api", "since_days": "<int>"}
    assert bash == {
        "command": f"<str len={len(command)}>",
        "env": "<object keys=1>",
        "argv": "<list len=2>",
        "n": "<null>",
    }
    blob = "".join(r.model_dump_json() for r in guard.records)
    for leaked in ["4111", "jane.doe", "example.com"]:
        assert leaked not in blob


def test_rejects_root_that_is_not_a_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        ToolGuard(tmp_path / "missing", _limits(), _Checkpoint())
    (tmp_path / "file").write_text("x")
    with pytest.raises(ValueError):
        ToolGuard(tmp_path / "file", _limits(), _Checkpoint())
