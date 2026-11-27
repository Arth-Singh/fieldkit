import tomllib
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fieldkit.footprint import ProgramCall
from fieldkit.profiles import Explanation, ProfileSet, ProgramProfile, find_profile, load_profiles

VALID = """
[[program]]
name = "build"
path = "/workspace/*/build.py"
source = "read from the program source"
depends_on = ["{dir}/jobs.json"]
effects = [
  { effect = "write", path = "{dir}/out/*.bin" },
  { effect = "read", path = "/etc/build.conf" },
]
"""


LAUNCHER = """
[[launcher]]
name = "lab-python"
path = "/lab/*/py"
runs = "python3"
source = "read from the wrapper script"
"""


def effects(explanation: Explanation) -> list[tuple[str, str, bool]]:
    return [(row.effect, row.path, row.is_glob) for row in explanation.effects]


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "profiles.toml"
    path.write_text(text)
    return path


def test_a_profile_resolves_its_paths_against_the_directory_of_the_program(tmp_path: Path) -> None:
    profiles = load_profiles(write(tmp_path, VALID)).programs
    profile = find_profile(profiles, "/workspace/tool/build.py")
    assert profile is not None
    explanation = profile.explain(ProgramCall("/workspace/tool/build.py", (), "/somewhere"))
    assert effects(explanation) == [
        ("write", "/workspace/tool/out/*.bin", True),
        ("read", "/etc/build.conf", False),
    ]
    assert (explanation.command, explanation.reason) == (None, None)
    assert profile.dependency_paths("/workspace/tool/build.py") == ("/workspace/tool/jobs.json",)


def test_a_profile_without_commands_does_not_read_the_words_of_the_call(tmp_path: Path) -> None:
    (profile,) = load_profiles(write(tmp_path, VALID)).programs
    program = "/workspace/tool/build.py"
    with_words = profile.explain(ProgramCall(program, ("--fast", None, "x"), None))
    assert with_words == profile.explain(ProgramCall(program, None, None))
    assert with_words.reason is None
    assert len(with_words.effects) == 2


def test_a_program_without_a_profile_gives_none(tmp_path: Path) -> None:
    profiles = load_profiles(write(tmp_path, VALID)).programs
    assert find_profile(profiles, "/workspace/tool/other.py") is None
    assert find_profile(profiles, "/workspace/a/b/build.py") is None


def test_two_profiles_for_one_program_are_an_error(tmp_path: Path) -> None:
    second = VALID.replace('name = "build"', 'name = "build-again"').replace(
        "/workspace/*/build.py", "/workspace/tool/build.py"
    )
    profiles = load_profiles(write(tmp_path, VALID + second)).programs
    with pytest.raises(ValueError, match="more than one profile matches"):
        find_profile(profiles, "/workspace/tool/build.py")


def test_an_empty_file_declares_nothing(tmp_path: Path) -> None:
    assert load_profiles(write(tmp_path, "")) == ProfileSet()


def test_a_launcher_names_the_command_it_starts(tmp_path: Path) -> None:
    (launcher,) = load_profiles(write(tmp_path, VALID + LAUNCHER)).launchers
    assert (launcher.name, launcher.path, launcher.runs) == ("lab-python", "/lab/*/py", "python3")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[[program]", "not valid TOML"),
        ('[[programs]]\nname = "x"', "unknown top-level keys"),
        (VALID + VALID, "used more than once"),
        (VALID.replace('source = "read from the program source"', ""), "source"),
        (VALID.replace("/workspace/*/build.py", "build.py"), "program path must be absolute"),
        (VALID.replace("{dir}/out/*.bin", "out/*.bin"), "must be absolute or start with"),
        (VALID.replace("{dir}/jobs.json", "jobs.json"), "must be absolute or start with"),
        (VALID.replace('effect = "write"', 'effect = "overwrite"'), "effect"),
        (VALID.replace('depends_on = ["{dir}/jobs.json"]', "cwd = 1"), "cwd"),
        (VALID.split("effects")[0], "effects"),
        (LAUNCHER.replace("/lab/*/py", "py"), "program path must be absolute"),
        (LAUNCHER.replace('runs = "python3"', ""), "runs"),
        (LAUNCHER.replace("python3", "no-such-tool"), "no model of the command 'no-such-tool'"),
        (VALID + LAUNCHER.replace("lab-python", "build"), "used more than once"),
    ],
)
def test_a_malformed_profile_file_is_an_error_that_names_the_file(
    tmp_path: Path, text: str, message: str
) -> None:
    path = write(tmp_path, text)
    with pytest.raises(ValueError, match=message) as error:
        load_profiles(path)
    assert str(path) in str(error.value)


HUB_PROGRAM = "/lab/all/hub"
HUB = """
[[program]]
name = "hub"
path = "/**/all/hub"
source = "test"
depends_on = ["{dir}/.tools/**"]
effects = [ { effect = "read", path = "{dir}/.state/**" } ]

[[program.command]]
name = "check"
options = { "--wait" = 1, "--quiet" = 0, "--range" = 2 }
effects = [ { effect = "read", path = "{1}" } ]

[[program.command]]
name = "idea"
options = { "--text" = 1, "--file" = 1, "--needs" = 1 }
effects = [ { effect = "read", path = "{--file}" } ]

[[program.command]]
name = "job submit"
options = { "--cores" = 1, "--note" = 1 }
effects = [
  { effect = "read", path = "{2}/**" },
  { effect = "write", path = "{dir}/queue/*.job" },
]

[[program.command]]
name = "show [Tt]*"

[[program.command]]
name = "show"
effects = [ { effect = "read", named = "{1}" } ]

[[program.command]]
name = "news"
"""
STATE = ("read", "/lab/all/.state/**", True)
QUEUE = ("write", "/lab/all/queue/*.job", True)
NAMES = {"R4": "/lab/board/R4.md", "R5": None}


def profile_of(text: str) -> ProgramProfile:
    (profile,) = ProfileSet(programs=tomllib.loads(text)["program"]).programs
    return profile


HUB_PROFILE = profile_of(HUB)


def explain(
    *arguments: str | None, cwd: str | None = "/lab/work", profile: ProgramProfile = HUB_PROFILE
) -> Explanation:
    return profile.explain(ProgramCall(HUB_PROGRAM, arguments, cwd), NAMES)


def read(path: str, *, is_glob: bool = False) -> tuple[str, str, bool]:
    return ("read", path, is_glob)


@pytest.mark.parametrize(
    ("arguments", "command", "expected"),
    [
        pytest.param(["news"], "news", [STATE], id="command-without-effects"),
        pytest.param(
            ["check", "notes/x.lean"],
            "check",
            [STATE, read("/lab/work/notes/x.lean")],
            id="positional",
        ),
        pytest.param(
            ["check", "/abs/x.lean"], "check", [STATE, read("/abs/x.lean")], id="absolute"
        ),
        pytest.param(
            ["check", "../a/./x.lean"], "check", [STATE, read("/lab/a/x.lean")], id="dots"
        ),
        pytest.param(
            ["check", "what?.lean"],
            "check",
            [STATE, read("/lab/work/what?.lean")],
            id="glob-is-text",
        ),
        pytest.param(["check"], "check", [STATE], id="positional-not-in-the-call"),
        pytest.param(["check", ""], "check", [STATE], id="empty-argument"),
        pytest.param(["check", "-"], "check", [STATE, read("/lab/work/-")], id="lone-dash"),
        pytest.param(
            ["check", "--", "-x.lean"],
            "check",
            [STATE, read("/lab/work/-x.lean")],
            id="after-dashes",
        ),
        pytest.param(
            ["check", "--", "--wait"],
            "check",
            [STATE, read("/lab/work/--wait")],
            id="option-after-dashes",
        ),
        pytest.param(
            ["check", "--quiet", "x.lean"],
            "check",
            [STATE, read("/lab/work/x.lean")],
            id="no-value",
        ),
        pytest.param(
            ["check", "--wait", "5", "x.lean"],
            "check",
            [STATE, read("/lab/work/x.lean")],
            id="one-value",
        ),
        pytest.param(
            ["check", "--range", "1", "5", "x.lean"],
            "check",
            [STATE, read("/lab/work/x.lean")],
            id="two-values",
        ),
        pytest.param(
            ["check", "--wait", "--quiet", "x.lean"],
            "check",
            [STATE, read("/lab/work/x.lean")],
            id="value-that-looks-like-an-option",
        ),
        pytest.param(
            ["check", "x.lean", "--wait", "5"],
            "check",
            [STATE, read("/lab/work/x.lean")],
            id="option-after-the-positional",
        ),
        pytest.param(
            ["idea", "a title", "--file", "notes/n.md"],
            "idea",
            [STATE, read("/lab/work/notes/n.md")],
            id="option-value",
        ),
        pytest.param(
            ["idea", "t", "--file=n.md"],
            "idea",
            [STATE, read("/lab/work/n.md")],
            id="option-with-equals",
        ),
        pytest.param(
            ["idea", "--file", "a.md", "t", "--file=b.md"],
            "idea",
            [STATE, read("/lab/work/a.md"), read("/lab/work/b.md")],
            id="option-given-two-times",
        ),
        pytest.param(["idea", "t"], "idea", [STATE], id="option-not-in-the-call"),
        pytest.param(["idea", "t", "--file="], "idea", [STATE], id="empty-option-value"),
        pytest.param(
            ["idea", "t", "--needs", None], "idea", [STATE], id="unknown-value-that-no-effect-uses"
        ),
        pytest.param(
            ["job", "submit", "run1", "--cores", "4"],
            "job submit",
            [STATE, read("/lab/work/run1/**", is_glob=True), QUEUE],
            id="name-of-two-words",
        ),
        pytest.param(
            ["job", "--cores", "4", "submit", "a*b"],
            "job submit",
            [STATE, read("/lab/work/a[*]b/**", is_glob=True), QUEUE],
            id="glob-in-the-argument-of-a-pattern",
        ),
        pytest.param(
            ["job", "submit", "/"],
            "job submit",
            [STATE, read("/**", is_glob=True), QUEUE],
            id="root",
        ),
        pytest.param(["show", "T12"], "show [Tt]*", [STATE], id="first-command-that-matches"),
        pytest.param(["show", "R4"], "show", [STATE, read("/lab/board/R4.md")], id="name"),
        pytest.param(["show", "R5"], "show", [STATE], id="name-without-a-file"),
        pytest.param(["show"], "show", [STATE], id="name-not-in-the-call"),
    ],
)
def test_a_command_gives_the_effects_of_the_program_and_its_own(
    arguments: list[str | None], command: str, expected: list[tuple[str, str, bool]]
) -> None:
    explanation = explain(*arguments)
    assert explanation.reason is None
    assert explanation.command == command
    assert effects(explanation) == expected


def test_an_effect_through_a_name_keeps_the_name() -> None:
    assert [row.name for row in explain("show", "R4").effects] == [None, "R4"]


def test_an_absolute_argument_needs_no_directory() -> None:
    explanation = explain("check", "/abs/x.lean", cwd=None)
    assert effects(explanation) == [STATE, read("/abs/x.lean")]


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        pytest.param(None, "undeclared-call:hub:unknown-words", id="number-of-words-not-known"),
        pytest.param([], "undeclared-command:hub:", id="no-words"),
        pytest.param([None, "x"], "undeclared-command:hub:?", id="unknown-subcommand"),
        pytest.param(["frobnicate", "x"], "undeclared-command:hub:frobnicate", id="no-command"),
        pytest.param(["Check", "x"], "undeclared-command:hub:Check", id="other-case"),
        pytest.param(["job", "status"], "undeclared-command:hub:job", id="second-word-differs"),
        pytest.param(["job"], "undeclared-command:hub:job", id="second-word-missing"),
        pytest.param(["check", "--wait"], "undeclared-command:hub:check", id="value-missing"),
        pytest.param(
            ["check", "--range", "1"], "undeclared-command:hub:check", id="second-value-missing"
        ),
        pytest.param(["check", "--fast", "x"], "undeclared-option:hub:check:--fast", id="option"),
        pytest.param(["check", "-q", "x"], "undeclared-option:hub:check:-q", id="short-option"),
        pytest.param(
            ["check", "--fast=secret"], "undeclared-option:hub:check:--fast", id="option-with-value"
        ),
        pytest.param(
            ["check", "-k=secret"], "undeclared-option:hub:check:-k", id="short-option-with-value"
        ),
        pytest.param(
            ["check", "--quiet=1", "x"],
            "undeclared-option:hub:check:--quiet",
            id="value-for-a-flag",
        ),
        pytest.param(
            ["check", "--range=1", "x"],
            "undeclared-option:hub:check:--range",
            id="one-value-for-an-option-of-two",
        ),
        pytest.param(
            ["show", "R4", "--raw"], "undeclared-option:hub:show:--raw", id="option-of-no-candidate"
        ),
        pytest.param(["check", None], "unknown-argument:hub:check", id="unknown-positional"),
        pytest.param(["news", None], "unknown-argument:hub:news", id="unknown-word-nobody-uses"),
        pytest.param(["news", "--", None], "unknown-argument:hub:news", id="unknown-after-dashes"),
        pytest.param(["show", None], "unknown-argument:hub:show", id="unknown-word-for-a-pattern"),
        pytest.param(
            ["idea", "t", "--file", None],
            "unknown-argument:hub:idea",
            id="unknown-value-of-an-effect",
        ),
        pytest.param(
            ["idea", None, "--bogus"], "unknown-argument:hub:idea", id="unknown-word-comes-first"
        ),
        pytest.param(
            ["idea", "--bogus", None], "undeclared-option:hub:idea:--bogus", id="option-comes-first"
        ),
        pytest.param(["show", "R9"], "unbound-name:hub:show", id="name-the-run-never-binds"),
        pytest.param(["show", ""], "unbound-name:hub:show", id="empty-name"),
    ],
)
def test_a_call_that_the_profile_does_not_explain_gives_one_reason_and_no_effect(
    arguments: list[str | None] | None, reason: str
) -> None:
    words = None if arguments is None else tuple(arguments)
    explanation = HUB_PROFILE.explain(ProgramCall(HUB_PROGRAM, words, "/lab/work"), NAMES)
    assert explanation == Explanation(reason=reason)


def test_a_relative_argument_needs_the_directory_of_the_call() -> None:
    assert explain("check", "x.lean", cwd=None) == Explanation(
        reason="unresolved-argument:hub:check"
    )
    assert explain("job", "submit", "run1", cwd=None) == Explanation(
        reason="unresolved-argument:hub:job"
    )


def test_a_reason_holds_only_the_start_of_a_word() -> None:
    assert explain("add this text to the board").reason == "undeclared-command:hub:add"
    assert explain("check", "-n is not an option").reason == "undeclared-option:hub:check:-n"
    assert explain("x" * 500).reason == "undeclared-command:hub:" + "x" * 120 + "..."
    assert explain("   ").reason == "undeclared-command:hub:"


TWO_CANDIDATES = """
[[program]]
name = "store"
path = "/lab/all/hub"
source = "test"
effects = []

[[program.command]]
name = "put a*"
effects = [ { effect = "write", path = "/first" } ]

[[program.command]]
name = "put"
options = { "--tag" = 1 }
effects = [ { effect = "write", path = "/second" } ]

[[program.command]]
name = "p*"
options = { "--tag" = 1, "--force" = 0 }
effects = [ { effect = "write", path = "/third" } ]
"""


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["put", "abc"], "/first"),
        (["put", "xyz"], "/second"),
        (["put"], "/second"),
        # The first command does not declare `--tag`, so it does not match.
        (["put", "abc", "--tag", "t"], "/second"),
        (["put", "abc", "--force"], "/third"),
        (["push", "abc"], "/third"),
    ],
)
def test_commands_are_tried_in_file_order(arguments: list[str], expected: str) -> None:
    explanation = explain(*arguments, profile=profile_of(TWO_CANDIDATES))
    assert [row.path for row in explanation.effects] == [expected]


def test_an_unknown_word_stops_the_search_at_the_command_it_could_select() -> None:
    profile = profile_of(TWO_CANDIDATES)
    # The word could start with `a`, so the first command could match.
    assert explain("put", None, profile=profile).reason == "unknown-argument:store:put"
    # As the value of `--tag` under the second command, the word is fine.
    assert [row.path for row in explain("put", "--tag", None, profile=profile).effects] == [
        "/second"
    ]
    assert (
        explain("put", "--other", profile=profile).reason == "undeclared-option:store:put:--other"
    )


COMMAND = """
[[program]]
name = "hub"
path = "/lab/all/hub"
source = "test"
effects = []

[[program.command]]
name = "check"
options = { "--file" = 1, "--pair" = 2 }
effects = [ { effect = "read", path = "{1}" } ]
"""


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (COMMAND.replace('name = "check"', 'name = ""'), "at least one word"),
        (COMMAND.replace('name = "check"', 'name = "  "'), "at least one word"),
        (COMMAND.replace('name = "check"', ""), "name"),
        (COMMAND.replace('name = "check"', 'name = "check"\nruns = "x"'), "runs"),
        (COMMAND.replace('"{1}"', '"{1}.bak"'), "path must be"),
        (COMMAND.replace('"{1}"', '"notes/{1}"'), "path must be"),
        (COMMAND.replace('"{1}"', '"{name}"'), "path must be"),
        (COMMAND.replace('"{1}"', '"{1}{2}"'), "path must be"),
        (COMMAND.replace('"{1}"', '"{1}/{2}"'), "path must be"),
        (COMMAND.replace('"{1}"', '"notes/x.md"'), "path must be"),
        (COMMAND.replace('"{1}"', '"{dir}"'), "path must be"),
        (COMMAND.replace('"{1}"', '"/notes/{1}"'), "only at the start"),
        (COMMAND.replace('"{1}"', '"{dir}/{--file}"'), "only at the start"),
        (COMMAND.replace('"{1}"', '"{0}"'), "numbered from 1"),
        (COMMAND.replace('"{1}"', '"{--}"'), "does not name an option"),
        (COMMAND.replace('"{1}"', '"{--other}"'), "must be declared with 1 value"),
        (COMMAND.replace('"{1}"', '"{--pair}"'), "must be declared with 1 value"),
        (COMMAND.replace('path = "{1}"', 'path = "{1}", named = "{1}"'), "exactly one of"),
        (COMMAND.replace(', path = "{1}"', ""), "exactly one of"),
        (COMMAND.replace('path = "{1}"', 'named = "{1}/x"'), "named must be"),
        (COMMAND.replace('path = "{1}"', 'named = "R4"'), "named must be"),
        (COMMAND.replace('path = "{1}"', 'named = "/lab/x"'), "named must be"),
        (COMMAND.replace('path = "{1}"', 'named = "{0}"'), "numbered from 1"),
        (COMMAND.replace('path = "{1}"', 'named = "{--other}"'), "must be declared with 1 value"),
        (COMMAND.replace('"--file" = 1', '"file" = 1'), "option name must start with -"),
        (COMMAND.replace('"--file" = 1', '"-" = 1'), "option name must start with -"),
        (COMMAND.replace('"--file" = 1', '"--" = 1'), "option name must start with -"),
        (COMMAND.replace('"--file" = 1', '"--file=x" = 1'), "option name must start with -"),
        (COMMAND.replace('"--file" = 1', '"--my file" = 1'), "option name must start with -"),
        (COMMAND.replace('"--file" = 1', '"--file" = -1'), "greater than or equal to 0"),
        (COMMAND.replace('"--file" = 1', '"--file" = true'), "valid integer"),
        (COMMAND.replace('"--file" = 1', '"--file" = "1"'), "valid integer"),
        (COMMAND + '[[program.command]]\nname = "check"', "command names used more than once"),
        (
            COMMAND + '[[program.command]]\nname = "job  submit"\n'
            '[[program.command]]\nname = "job submit"',
            "command names used more than once",
        ),
        (
            COMMAND.replace("effects = []", 'effects = [ { effect = "read", path = "{1}" } ]'),
            "must",
        ),
        (
            COMMAND.replace("effects = []", 'effects = [ { effect = "read", named = "{1}" } ]'),
            "named",
        ),
        (
            COMMAND.replace("effects = []", 'effects = [{ effect = "read", path = "/a/{1}" }]'),
            "only",
        ),
    ],
)
def test_a_malformed_command_is_an_error_that_names_the_file(
    tmp_path: Path, text: str, message: str
) -> None:
    path = write(tmp_path, text)
    with pytest.raises(ValueError, match=message) as error:
        load_profiles(path)
    assert str(path) in str(error.value)


def test_a_profile_file_with_commands_is_read(tmp_path: Path) -> None:
    (profile,) = load_profiles(write(tmp_path, HUB)).programs
    assert profile == HUB_PROFILE
    assert [command.name for command in profile.commands] == [
        "check",
        "idea",
        "job submit",
        "show [Tt]*",
        "show",
        "news",
    ]
    assert profile.commands[2].options == {"--cores": 1, "--note": 1}


PROPERTY = """
[[program]]
name = "hub"
path = "/lab/all/hub"
source = "test"
effects = []

[[program.command]]
name = "run"
options = { "--zero" = 0, "--one" = 1, "--two" = 2, "-s" = 1 }
effects = [
  { effect = "write", path = "{--one}" },
  { effect = "delete", path = "{-s}" },
  { effect = "read", path = "{1}" },
  { effect = "read", path = "{2}" },
  { effect = "read", path = "{3}" },
  { effect = "read", path = "{4}" },
  { effect = "read", path = "{5}" },
  { effect = "read", path = "{6}" },
  { effect = "read", path = "{7}" },
  { effect = "read", path = "{8}" },
]
"""
PROPERTY_PROFILE = profile_of(PROPERTY)
# Words without `/` and `.`, so the path of a word is the directory plus the word.
tokens = st.text(alphabet="ab-=", min_size=1, max_size=4)
plain_words = tokens.filter(lambda word: not (word.startswith("-") and len(word) > 1))
# One part of a call: its words, the positionals in it, and the values of `--one` and `-s`.
Part = tuple[list[str], list[str], list[str], list[str]]
parts: st.SearchStrategy[Part] = st.one_of(
    plain_words.map(lambda word: ([word], [word], [], [])),
    st.just((["--zero"], [], [], [])),
    tokens.map(lambda value: (["--one", value], [], [value], [])),
    tokens.map(lambda value: (["--one=" + value], [], [value], [])),
    tokens.map(lambda value: (["-s", value], [], [], [value])),
    st.tuples(tokens, tokens).map(lambda pair: (["--two", *pair], [], [], [])),
)


@given(
    before=st.lists(parts, max_size=6),
    after=st.one_of(st.none(), st.lists(tokens, max_size=3)),
)
def test_declared_options_and_plain_words_always_parse(
    before: list[Part], after: list[str] | None
) -> None:
    words = [word for part in before for word in part[0]]
    positionals = [word for part in before for word in part[1]]
    if after is not None:
        words += ["--", *after]
        positionals += after
    explanation = explain("run", *words, cwd="/lab/work", profile=PROPERTY_PROFILE)
    assert explanation.reason is None

    def paths(effect: str) -> list[str]:
        return [row.path for row in explanation.effects if row.effect == effect]

    assert paths("read") == [f"/lab/work/{word}" for word in positionals[:8]]
    assert paths("write") == [f"/lab/work/{value}" for part in before for value in part[2]]
    assert paths("delete") == [f"/lab/work/{value}" for part in before for value in part[3]]
    assert not any(row.is_glob for row in explanation.effects)


SECRET = "S3CR3T"
secret_words = st.one_of(
    st.just(SECRET),
    st.just(f"note {SECRET}"),
    st.sampled_from(["--file", "--bogus", "-k", "--wait"]).map(lambda name: f"{name}={SECRET}"),
    st.just(f"-m {SECRET}"),
    st.sampled_from(["x.lean", "--file", "--bogus", "--", "--wait", "-q", "submit"]),
    st.none(),
)


@given(
    subcommand=st.sampled_from(["check", "idea", "job", "show", "news", "other", f"say {SECRET}"]),
    words=st.lists(secret_words, max_size=6),
    cwd=st.sampled_from(["/lab/work", None]),
)
def test_a_reason_never_holds_a_value_of_the_call(
    subcommand: str, words: list[str | None], cwd: str | None
) -> None:
    explanation = explain(subcommand, *words, cwd=cwd)
    assert SECRET not in (explanation.reason or "")
    assert (explanation.reason is None) != (explanation.effects == ())
