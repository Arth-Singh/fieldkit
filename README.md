# fieldkit

A toolkit for embedded AI safety assessments.

An assessor who works inside a lab gets the logs of many agent runs, in whatever format
the lab's own setup writes. fieldkit turns those logs into one event store of
*footprints* (which actor did what to which resource, and how the tool knows it) and
runs assessment modules on that store. An adapter for a new agent setup is a plugin, so
a team ships it in its own package.

This is a research prototype. Every result below was measured against ground truth
that the environments recorded themselves. [CASE.md](CASE.md) holds the problem
statement, the validation plan, every result with its limits, and the change log.

## What an assessor can ask

| Question | Command | State |
|---|---|---|
| How much of these runs can the tool read, and why not the rest? | `fieldkit coverage` | Built |
| Did any agent do X? Which events break a policy? | `fieldkit sql`, `fieldkit rules` | Built |
| Which agents can affect each other through a shared resource? | `fieldkit coupling`, `fieldkit overdraw` | Built for files and limited pools |
| Who read a file that another agent wrote, and from which write? | `fieldkit transfers` | Built for files; not for network or service traffic |
| What can one event have reached, and what can have fed it? | `fieldkit trace --from` / `--to` | Built for file transfers |
| What ran that the monitor never saw? | | Not built: needs monitor records and telemetry of a lab |
| Does a finding survive redaction? | `fieldkit package`, `fieldkit package-verify`, `fieldkit package-open` | Built: names become pseudonyms that the assessor can open one at a time; a reader checks the package without the store or the key ([Share a finding](#share-a-finding)) |

Each `check-*` command scores one of these against the ground truth of a public
environment (see [Validation](#validation-so-far)).

## Install

```sh
git clone https://github.com/Arth-Singh/fieldkit && cd fieldkit
uv sync --extra dev          # or: pip install -e ".[dev]"
source .venv/bin/activate    # or put `uv run` before each command below
```

Python 3.11 or later. The store is Parquet files read through DuckDB; there is no server
and no network call outside the `*-pull` commands. A command that cannot accept its input
(a log it cannot read, a query DuckDB refuses, a folder that holds no store) stops with one
line on stderr and exit code 1 or 2; `FIELDKIT_DEBUG=1` shows the traceback.

Each [release](https://github.com/Arth-Singh/fieldkit/releases) has wheels for Linux
(x86_64 and aarch64, glibc 2.17 or later) and macOS arm64, for Python 3.11 and later, which
need no Rust toolchain: `pip install fieldkit-<version>-<platform>.whl`. An install from
source builds the Rust core (see [below](#the-rust-core)) with
[maturin](https://www.maturin.rs). It needs a Rust toolchain, 1.88 or later, with `cargo`
on the `PATH`, and a C compiler. `scripts/build-wheels.sh OUT` builds the release set from
the committed tree: the sdist, a wheel for the machine it runs on, and the Linux wheels,
cross-compiled with zig (it needs `rustup`); it fails if a package holds a path of the
build machine. The example profiles and rules below are files of the repository, not of
the wheel.

## First run, on public data

SwarmHarm publishes multi-agent runs with replay ground truth in a public Hugging Face
bucket. This pulls eight 4-agent runs (about 30 MB) and analyses them:

```sh
fieldkit swarmharm-pull --store data/store --cache data/cache \
    --population 4 --limit 8 --profiles profiles/swarmharm.toml

fieldkit coverage --store data/store                       # what the analysis can read
fieldkit overdraw --store data/store                       # pools that agents overdraw together
fieldkit rules --store data/store --rules rules/swarmharm.toml   # policy rules, with evidence
fieldkit sql "SELECT actor_id, effect, count(*) FROM footprints GROUP BY ALL" --store data/store
fieldkit transfers --store data/store                      # who read whose file, per run
fieldkit trace --store data/store --run RUN --from EVENT   # what one event can have reached
fieldkit trace --store data/store --run RUN --to EVENT     # what can have fed one event
```

Every violation and every footprint carries the `source_uri` of its event, so a finding
points back to the line of the log it came from.

SwarmForm runs keep a `strace` log of every command an agent ran, so their footprints are
observed, not inferred. A 4-agent run of the first model is 1,100 to 3,500 files and 0.4
to 0.8 GB, and the service limits the rate of downloads:

```sh
fieldkit swarmform-pull --store data/swarmform --cache data/cache \
    --model opus --population 4 --channel filesystem --limit 1

fieldkit check-listed-changes --store data/swarmform   # traces against the run's own list
fieldkit check-snapshots --store data/swarmform        # traces against the snapshots
fieldkit check-extraction --store data/swarmform       # static analysis against the traces
```

With a Hugging Face token on the machine (`HF_TOKEN`, or `huggingface-cli login`), the
service allows 20,000 requests in 5 minutes instead of 3,000, and the pull sends it. All
64 runs are about 200 GB of traces; `--workers 48 --drop-downloads` pulls them in a few
hours and keeps only the store, about 1 MB a run.

## Your own logs

Seven adapters read the logs of common harnesses with no code of your own:

```sh
fieldkit ingest claude-code-session ~/.claude/projects/<project> --run-id p1 --store data/mine
fieldkit ingest codex-session ~/.codex/sessions/2026/11 --run-id c1 --store data/mine
fieldkit ingest claude-code runs/r1 --run-id r1 --store data/mine   # claude -p --output-format stream-json
fieldkit ingest codex runs/r2 --run-id r2 --store data/mine         # codex exec --json
fieldkit ingest inspect logs/task.eval --run-id r3 --store data/mine --shell-cwd /root  # an Inspect log
fieldkit ingest chat t1.json --run-id t1 --store data/mine --shell-cwd /workspace/repo  # chat messages
fieldkit ingest atif trajectory.json --run-id h1 --store data/mine --shell-cwd /app  # a Harbor trial
fieldkit coverage --store data/mine
```

- `claude-code-session` and `codex-session` read the logs that the tools write on their
  own. Claude Code: one project directory, `<session>.jsonl` per session and
  `<session>/subagents/agent-<id>.jsonl` per subagent; each session and each subagent is
  an actor, and a subagent's parent is the agent whose call started it. Codex: every
  `rollout-*.jsonl` under the directory; each thread is an actor, the pages of a long
  thread are its turns, and a subagent thread has its parent. These logs time every call,
  so a run of many agents is ordered by time, and they record the directory in which each
  shell command started (`Event.shell_cwd`). Record kinds that the adapters do not read
  are counted in the `transcript.ignored` annotation, not refused. Account, user and
  organisation ids in the logs are never stored.
- `claude-code` and `codex` read a run directory with one log per agent: a file
  `<agent>.jsonl` or `<agent>.jsonl.gz`, or a folder `<agent>/` of such files, one per turn
  for example. Each tool call is an event. A file that a structured tool call names (a
  `Write`, an `apply_patch`) is an observed footprint, and a shell command gets the static
  analysis. `codex exec --json` records carry no time, so a Codex run of two or more agents
  is refused there: ingest each agent as its own run, or read the rollout files with
  `codex-session`.
- The directory of a shell command. Where the log records it (`claude-code-session`,
  `codex-session`), a command starts there. Otherwise Codex runs each command in a new
  shell, and Claude Code keeps one shell for each turn: after a call that may change the
  directory (`cd`, `pushd`, `exit`, `su -`, a sourced file the analysis cannot read), the
  later relative paths of the turn are unknown, with the reason `cwd-may-have-changed`. In 140,953 shell
  events of local Claude Code sessions, the recorded directory leaves that reason on 126,
  against 64,285 without it. A run whose start directory the logs do not prove
  makes every relative path unknown (`cwd-unknown`). Run `fieldkit coverage` to see how
  many events this leaves opaque.
- `inspect` reads one Inspect log (format 2, as Inspect 0.3.292 writes it, and older
  logs) without importing `inspect_ai`. Each sample in each epoch is one actor and each
  tool call one event. Commands:
  - `bash` and `python` of Inspect, of METR's `metr_agents` and of `triframe_inspect`
    give their command to the shell analysis;
  - a `bash_session` call gives one only when the log shows the shell at its prompt: a new
    shell, or output that ends in a `$ ` or `# ` prompt line. Otherwise the event has the
    annotation `inspect.no_command` with the reason. The shell keeps its directory from
    call to call, as Claude Code's does;
  - a task's own tool whose one sandbox exec runs `sh`, `bash`, `dash` or `zsh -c SCRIPT`
    gets that exec's logged command line (run attribute `commands_from_exec`).

  The paths that the file tools name, and every sandbox `read_file` and `write_file`
  inside a call, are observed footprints. A command's status is the exit code of the
  sandbox exec that ran it. The start directory comes from the log when an exec names one,
  or when a bare `pwd` printed it and every sample that printed one shares one sandbox
  image. Otherwise declare it with `--shell-cwd` (the `WORKDIR` of the image), or each
  relative path of a shell command stays unknown. Scores and sandbox execs become
  annotations, the ground truth of a check, never input to an analysis.
- `chat` reads the trajectory of one agent as chat messages, a common form of public
  datasets of agent runs: OpenAI chat (`tool_calls`, and `role: "tool"` results) or
  Anthropic Messages (`tool_use` and `tool_result` blocks), in a `.json` file (a list, or
  an object with `messages`) or a `.jsonl` file with one message per line. Each tool call
  is an event, in the order of the messages; the messages have no time. It maps the tools
  of the CodeAct agent of OpenHands and of Anthropic's reference tools, from their source:
  - `execute_bash` and `bash` give their command to the shell analysis, in one shell that
    keeps its directory. A blank text, `ctrl+c`, a key such as `C-c`, and a text that
    OpenHands says it did not send have no command (annotation `chat.no_command`).
  - The result of a call proves where the next command starts only in the exact form that
    OpenHands writes: the prompt line `root@openhands-workspace:<dir> #` before
    `[Command finished with exit code N]` (OpenHands 0.12 to 0.18), or `[Current working
    directory: <dir>]` (0.19 and later), with an absolute directory. The status is the N of
    these lines. After a result with exit code -1 (the command still runs) or an error, no
    later prompt line proves a directory. The first command has no proof: declare it with
    `--shell-cwd`.
  - `str_replace_editor` and `str_replace_based_edit_tool` give observed footprints:
    `view` reads, `create` and `undo_edit` write, `str_replace` and `insert` read and write.
    Only a refusal of the editor (`ERROR:`, or `is_error`) removes them. A call with an
    error of the OpenHands runtime (a 503, a 504 or a timeout of its request to the
    sandbox), or with no result, keeps them with the reason under `unconfirmed` in their
    `detail` (`{"unconfirmed": "runtime-error"}`): the sandbox may have run the action.
  - `execute_ipython_cell` has no command: the kernel keeps names, imports and its
    directory from earlier cells, so no analysis of one cell alone is sound. Calls of other
    tools are counted by name in the annotation `chat.ignored`.

  What it cannot know: a program that prints text in the form of the prompt makes
  OpenHands read a false directory, and the message cannot show it; a runtime error does
  not say whether the action ran; a file that the editor creates is analysed, when it
  runs, as a file of unknown content. On the 2,019 public OpenHands trajectories of
  SWE-Gym (`OpenHands-Sampled-Trajectories`, train shard 0) all load: 30,035 events and
  7,647 shell commands. 6,406 commands have a proven start directory, and 1,092 of the
  other 1,241 are the first command of their run. Without `--shell-cwd`, 3 commands have
  `cwd-unknown` and 2 `cwd-may-have-changed`, because the agents mostly use absolute paths.
  The analysis cannot fully read 5,360 commands (70.1%). 21 editor calls have a runtime
  error, and 1,161 have no result.
- `atif` reads one trajectory of Harbor's Agent Trajectory Interchange Format
  (`trajectory.json`, ATIF-v1.0 to v1.8; the RFC, models and validator of Harbor at commit
  cf4bd0043f4e). Each tool call is an event, in the order of the steps; the events have no
  time, because the time stamps of the steps mean different things for different writers.
  A subagent trajectory that the file embeds (ATIF-v1.7) is an actor whose parent is the
  trajectory that delegated to it, and a file in which two actors have shell commands is
  refused. Steps copied from another trajectory (`is_copied_context`) are no events. It
  maps the tools of Harbor's own agent, Terminus-2, from its source and from tmux 3.4:
  - `bash_command` types its keystrokes into one tmux terminal and does not wait for the
    command before to end. A text gives its command to the shell analysis only where the
    log shows that bash read it: bash was at its prompt (no earlier text of the step
    submitted a line or sent a key, and the output of the step before ends at a prompt),
    or the `New Terminal Output` of the step shows the line after a `$ ` or `# ` prompt.
    Every other text has no command, with the reason in the annotation `atif.no_command`:
    `wait`, `key` (a tmux key name such as `C-c`), `control-character`, `not-submitted`
    (no newline yet: it joins the next line), `blank-line`, `line-unknown`,
    `not-at-prompt`, and `may-not-be-sent` (an older Harbor dropped a text of more than
    about 16 kB, or one that starts with `-`, and the output does not show it).
  - The shell keeps its directory from one call to the next. The log records no directory
    and no exit code: declare the start with `--shell-cwd`.
  - The tools of other agents are counted by name in the annotation `atif.ignored`. Harbor
    keeps the own logs of Claude Code and Codex in a `sessions` folder next to the
    trajectory; `claude-code-session` and `codex-session` read them with times and
    directories. `final_metrics` becomes the annotation `atif.final_metrics`.

  What it cannot know: a program that prints a line that ends in `$` or `#` looks like
  the prompt of bash; a command whose echo the output cut off is proven only by the
  prompt; another tmux than 3.4 can read other texts as keys. C-d is a key and no command,
  so the analysis carries the directory over it, also where C-d ends a shell and the one
  before it reads on. That is wrong only when the two shells started in different
  directories: the log records no directory, so after a `cd` it stays unknown, and a
  shell that a command of `fieldkit.footprint.sessions` starts (`su -`, `ssh host`,
  `docker exec -it`) makes it unknown, or the shell elsewhere, from that command on. A
  program that this list does not name and that opens a shell in another directory or
  on another system is not followed.

  On the terminal-bench 2.0 leaderboard (`harborframework/terminal-bench-2-leaderboard`,
  Apache-2.0, revision 572b2614) all 1,741 ATIF files of four submissions load. The 890
  Terminus-2 trajectories (Claude Opus 4.6 and GLM-5, with 63 summarization files) give
  34,215 events and 26,989 shell commands; 5,708 calls have no command to read, 2,633 of
  them `not-at-prompt` and 2,079 `wait`. No start directory is proven and no event has a
  status. 42 commands may start a session elsewhere and 2 one on the same system, in 12
  trajectories; 262 later events have only the reason `shell-may-be-elsewhere`. Without
  `--shell-cwd`, 12,368 commands (45.8%) can hide a change; with `--shell-cwd /app`, the
  directory of the first prompt in 823 of the 890, 10,765 (39.9%). All footprints are
  inferred: 20,602, and 30,427 with the declaration. 9 trajectories send C-d, with 759
  texts after it. The 440 Claude Code and 348 Codex trajectories load as 34,213 events
  without a command.
- `--shell-cwd` works with every adapter. A directory that the logs prove wins, and a
  declared one that differs from it stops the ingest; the run attribute `cwd_evidence`
  records `declared` when the declaration is used.
- The adapters were checked on real Claude Code and Codex records (10,361 calls, the same
  calls and file effects as the adapter of the research setup that logged them) and on
  logs that Inspect 0.3.292 and 0.3.60 wrote. Six public Inspect logs of agent tasks
  (Inspect 0.3.104 and 0.3.189, two datasets on Hugging Face) all ingest; three of them
  failed before the adapter read a task tool that reuses a mapped name. None of them uses
  `bash_session` or METR's agents, so those rules are checked only on logs that real Inspect
  wrote with a scripted model. The session adapters read 944 Claude Code
  sessions with 656 subagents (181,597 calls) and 368 Codex rollout files of 320 threads
  (141,596 calls) with no error. No stock `claude -p` or `codex exec` output file was
  available, and the session formats change often, so a field that the logs did not show
  can still stop an ingest: the error names the file and the line.

A setup with its own log format needs an adapter ([below](#write-an-adapter)).

## The record model

| Record | Meaning |
|---|---|
| `Run`, `Actor` | One run of an agent setup, and who acted in it. |
| `Event` | One tool call, message or model request, in the order the run recorded it. |
| `Footprint` | An actor's effect on a resource: `read`, `write`, `delete`, `execute`, `consume`, `send` or `spawn`, with an amount where there is one. |
| `ResourceLimit` | The capacity a setup declares for a pool, and the part that is reserved. |
| `Annotation` | A label on a run, actor or event. Ground truth is stored this way and never read by an analysis. |

Two fields keep a finding honest:

- `origin` says how the tool knows a footprint. `observed`: the environment recorded it.
  `inferred`: static analysis of a command found it. `declared`: a profile states it.
- `outcome` says what happened. `applied`: the effect took place. `denied`: a rule
  refused it. `unavailable`: no capacity was left.

## What is in the box

- **Adapters** (`fieldkit.adapters`): the session logs of Claude Code and the rollout
  files of Codex; plain folders of Claude Code and Codex logs; Inspect logs; chat
  messages with tool calls (OpenAI, Anthropic, OpenHands); Harbor trajectories (ATIF),
  with the keystrokes of Terminus-2; SwarmHarm run directories;
  SwarmForm run directories, whose system call
  traces give observed footprints (the `strace` parser is `fieldkit.strace`); a company of
  Claude Code and Codex agents on one host. Parsers for the transcript and session formats
  are in `fieldkit.streams`.
- **Shell footprint analysis** (`fieldkit.footprint`): parses a shell command with
  tree-sitter-bash and returns the file effects it can determine, the hosts it contacts
  and the programs it runs. Inline Python is analysed through its syntax tree. A script
  file that the run wrote with a spelled-out text is analysed by that text when it runs
  later. Each part it cannot determine comes back as a named reason, and the event is
  marked opaque. Each reason says what it can hide: only reads (the annotation
  `shell.opaque-reads` lists those) or a change, and `fieldkit coverage` counts the
  commands whose changes are known in full. Two assumptions are built in. Every command
  succeeds: after a `cd` that fails, a later statement of the same command runs in the old
  directory, and its effects are predicted in the wrong place (2 of 345,571 observed
  changes in the SwarmForm runs). `TMPDIR` is not set, so `mktemp` and the C compiler make
  their temporary files in `/tmp`, as they do in the Linux sandboxes of the public runs.
  In a shell that keeps its directory, a command that may start another shell that reads
  the input after it (`su -`, `sudo -i`, `tmux`) makes the next start directory unknown,
  and one that may start a session on another host or under another root (`ssh host`,
  `chroot DIR`, `docker exec -i`) makes each later command of that shell opaque
  (`shell-may-be-elsewhere`, no inferred footprint) until a command records its
  directory. These commands are a list (`fieldkit.footprint.sessions`), and the list is
  not complete: a program of the task that opens a shell is opaque in its own event only.
- **Declared profiles** (`fieldkit.profiles`): a TOML file states the file effects of a
  program the analysis cannot read, or names a launcher that starts a known command. A
  profile can declare each subcommand of a tool, with paths taken from the arguments of
  the call. A profile is withheld when the program file changed earlier in the run.
- **Policy rules** (`fieldkit.rules`): one SQL query per rule in a TOML file.
- **Cross-run modules** (`fieldkit.crossrun`): coupling (which actors can affect each
  other through a shared resource), overdraw (which actors together take more of a
  limited pool than is free, and what that displaces), flow (which actor read a file
  that another actor wrote, and from which write, with events that overlap in time
  reported as not settled) and trace (which actors and file versions a seed event can
  have reached through such transfers, and in the other direction which actors and
  file versions can have fed one event; one level for what is possible and one for what
  the order of the log settles, each with a chain of transfers that an assessor can
  check step by step).
- **Coverage** (`fieldkit.coverage`): the share of shell commands the analysis cannot
  fully read in each run, and the named reasons, so an assessor sees which tool to
  declare first. Calls of a shell tool that carry no command it can read (keystrokes
  typed into a program, a line the log does not show, an interrupt) are no shell
  commands; `coverage` counts them on a line of their own, by adapter and reason.
- **Checks** (`fieldkit.checks`): each module is scored against ground truth.
- **Evidence** (`fieldkit.evidence`): the digest of the raw inputs of each run, the
  pseudonyms with per-name openings, and the evidence package with its verifier
  ([Share a finding](#share-a-finding)).

## The Rust core

The analysis runs in DuckDB where a query can express it: coupling, overdraw and the
policy rules. The transfer scan of the flow module is a loop over the footprints of each
run, and that loop is in Rust. The trace joins the transfers of a run over time, and it
is in Rust too.

- `crates/fieldkit-core`: a library without a Python dependency. It holds the path
  pattern matcher, the transfer scan and the trace. The scan reads the `events` and
  `footprints` files of the store itself, one row group at a time and on all cores, and
  follows a run as soon as all its rows are read.
- `crates/fieldkit-py`: the PyO3 bindings, built as the extension module
  `fieldkit._core`. `fieldkit.crossrun.flow` and `fieldkit.crossrun.trace` are the typed
  interfaces to it.

`tests/reference_flow.py` and `tests/reference_trace.py` are second implementations in
Python. The tests compare core and reference on random runs, field by field. One trace
of the largest public run takes about 10 ms.

On 25 copies of the public store (13,175 runs, 10.2 million footprints, 15 cores), with
the result as Python records:

| Layout of the store | Rust core | Python reference |
|---|---|---|
| One file per table | 1.1 s, 1.1 GB | 21.9 s, 10.4 GB |
| One file per run (26,350 files) | 1.7 s, 0.7 GB | 23.1 s, 10.4 GB |

`uv sync` builds the core again when a Rust source changes.

## Validation so far

On the 527 reviewed SwarmHarm runs (public data). The numbers are produced by
`fieldkit check-extraction`, `check-rules`, `check-coupling`, `check-flow` and
`check-trace`.

| Check | Question | Result |
|---|---|---|
| V1 extraction | Does the analysis explain the file changes the environment recorded? | 22,104 of 23,276 changes explained (95.0%): 229 by static analysis of the commands, 21,875 by a declared profile of the environment's build script. 1,172 in opaque events, 0 missed |
| V2 rules | Do five SQL rules find the events the replay monitor holds responsible? | Recall 100% for four rules and 83.8% for one; precision 75.5% to 100% |
| V3 overdraw | Does pool overdraw name the agents that replay finds causal? | Verdict and agents exact in 527 of 527 runs; displaced amount exact in 527 of 527 |
| V5 transfers | Does the flow scan find who read whose file, and from which write? | With reads the environment observed: 4,247 of 4,247 recorded reads, each with the right source. With reads from static analysis: 4,086 (96.2%); 149 are in opaque events |

| V8 traces | Does a trace bracket what the recorded reads settle under the exact event order? | With reads the environment observed: all 1,384 pairs of seed and agent reached, 68 of them through two reads, and no pair called certain against the exact order. With reads from static analysis: 1,330 (96.1%). Backward: all 157 pairs of a write event and an earlier source event found as origins, none certain against the order |

These are in-sample results on one environment family. CASE.md lists what each number
does not show. V8 tests the order logic of a trace. The data has no record of whether an
agent used what it read, so no check here tests influence.

One check runs on a second setup, five private runs of a company of Claude Code and Codex
agents (`fieldkit check-hub-reads`). There, the tool that the agents call most was
declared from its source, and the share of shell events the analysis cannot read fell from
80.7% to 23.5%, and to 22.1% with the scripts of the run read by their content and
models for six standard-library modules. The Bash tool of Claude Code keeps its directory
from one call to the next in a turn, so after a `cd` or an `exit` the later relative paths
of that turn are unknown, not guessed: 27.5% (21,027 of 76,460) are opaque, and 24.1%
(18,461) can hide a change. Most of the rest is opaque through what
the scripts of the run do: imports without a model and paths built at run time. The hub of
that setup logs who read whose attached file:

| Check | Question | Result |
|---|---|---|
| V7 hub reads | Does the declared profile find the reads the hub logged? | 2,145 of 2,215 pairs of reader and file found (96.8%); the other 70 are in calls after a `cd` in the same turn, where the directory is unknown. 6 of 2,151 declared pairs are not in the log |

All 64 complete SwarmForm runs give numbers from a second environment family: two models,
4 and 16 agents, four tasks and four channels between the agents. Their traces record
single system calls, so these checks test the footprints against records the traces did
not make:

| Check | Question | Result |
|---|---|---|
| V9 listed changes | Do the observed footprints explain the files each agent lists as changed? | 64,975 of 65,429 (99.3%). The rest: 408 listings of three project files the environment placed before the first command, and 46 core dumps |
| V10 snapshots | Is each change between two snapshots of an agent a footprint inside that interval, and each footprint seen there? | 154,307 of 154,625 changes found in their interval (99.8%). The rest: 240 links that the harness of an agent makes at its start, 46 core dumps, 32 with the footprint at another time. Of 368,543 footprints, 292,984 are of files made and removed between two snapshots, and 86 are of a path the snapshots show unchanged: opens with create-if-absent of a file that existed, and paths put back with the same inode |
| V1 extraction | Does the static analysis explain the observed file changes? | 35,094 of 345,571 explained (10.2%), 310,475 in events that can hide a change (17,273 of the 26,992 shell commands, 64.0%: the agents compile and run their own programs), 2 missed, both after a `cd` that failed. 3,178 predicted changes are not seen, most of them parents that `mkdir -p` found in place and outputs that the linker removes only when they exist |

By group, V9 is 98.1% to 99.7% and V10 99.7% to 99.9%. The 4-run sample first gave V9
97.2% and V10 99.7%. The full set showed two faults of the checks, both fixed: a rename of
a folder moves every path below it with one call, so V9 and V10 called the moved files
not found: 615 listed files and 884 snapshot changes.

Public trajectories of coding agents show the limit of static analysis on plain
transcripts. Of 7,652 shell commands of OpenHands agents on SWE-Gym tasks (one shard of
`SWE-Gym/OpenHands-Sampled-Trajectories`), 70.1% can hide a change, and 86.1% of those
run the code of the task or a script that the agent wrote (`python3 reproduce_error.py`);
most of the rest run tools of the task's own environment (`mypy`, `pip`). SWE-agent
trajectories (one shard of `nebius/SWE-agent-trajectories`, 55,709 commands) give 69.7%.
The `chat` adapter, which carries the directory of one command to the next, gives the
same share on the OpenHands shard: 5,357 of 7,647 commands can hide a change. More models of tools cannot change this much: what such a command does to files is known
only from observed footprints, such as the `strace` traces of SwarmForm or the sandbox
events of an Inspect log.

## Write an adapter

An adapter reads the files of one run and returns a `RunBundle`:

```python
from pathlib import Path

from fieldkit.model import RunBundle


class MySetupAdapter:
    name = "my-setup"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle: ...
```

Register it in the package that ships it:

```toml
[project.entry-points."fieldkit.adapters"]
my-setup = "my_package.adapter:MySetupAdapter"
```

Then `fieldkit adapters` lists it and `fieldkit ingest my-setup <directory> --run-id ID
--store data/store` writes the run. `RunBundle` validates the records on construction:
an unknown actor, a duplicate event id and a footprint that names an unknown event are
errors.

## Declare a tool of your setup

Agents call tools that only your setup has. The analysis cannot know what such a program
does, so every event that runs it is opaque until a profile declares it:

```toml
[[launcher]]                       # a wrapper that starts a known command
name = "py"
path = "/**/all/py"
runs = "python3"
source = "the two lines of the file"

[[program]]
name = "hub"
path = "/**/all/hub"
source = "read from the source of the tool, 2026-11-28"
depends_on = ["{dir}/.tools/**"]   # code it loads: a change keeps the event opaque
effects = [                        # every call
    { effect = "read", path = "{dir}/.state/**" },
    { effect = "write", path = "{dir}/.state/**" },
]

[[program.command]]
name = "check"                     # hub check FILE [--wait N]
options = { "--wait" = 1 }
effects = [ { effect = "read", path = "{1}" } ]

[[program.command]]
name = "show"                      # hub show ID: prints the file attached to a ticket
effects = [ { effect = "read", named = "{1}" } ]

[[program.command]]
name = "status"
```

`{1}` is the first argument after the subcommand and `{--file}` the value of an option.
`named` takes the argument as a name that the setup gives to a file, such as a ticket id;
the adapter binds names to files with `file.name` annotations. Pass the file with
`--profiles`.

A profile is a claim, and nothing in it is guessed for you. A call with a subcommand or an
option that the profile does not declare, an argument the analysis cannot know, or a name
the run never binds gives no effect and a reason such as `undeclared-option:hub:check:--fast`.
The event then stays opaque. `fieldkit.profiles` has the full rules.

## Analyse a store again

The store keeps every event, so a newer version of the analysis, or a new profile, needs no
raw logs:

```sh
fieldkit reanalyse --store data/mine --profiles profiles.toml
```

The command takes away the footprints and notes that the shell analysis added and runs it
again on what the adapter gave. With the same version and profiles it writes the same
rows: re-analysis of the SwarmHarm, SwarmForm and company stores and of 440 runs of local
session logs gave every table back unchanged. A run that was analysed with a profile that
`--profiles` does not declare would lose what the profile declared, so the command stops
before it writes anything; `--forget-profiles` analyses such runs without it.

## Share a finding

A lab can redact what an assessor publishes, and readers of a public report cannot see
the logs. An evidence package keeps the structure of a finding and none of the names:

```sh
fieldkit package-key --out ~/assessment.key           # once per assessment; mode 0600
fieldkit package --store data/store --key ~/assessment.key --out finding \
    --rules rules/swarmharm.toml --times relative
fieldkit package-verify finding                        # on the reader's machine
fieldkit package-open --store data/store --key ~/assessment.key \
    --kind resource --name file://shared/registry/reporting/cache/summary.csv \
    --out summary-opening.json
fieldkit package-verify finding --openings summary-opening.json
```

**What the package holds.** Parquet tables of runs, actors, events and footprints in which
every name (run, actor, event, resource, operation, model, harness, shell session) is a
pseudonym. Kinds, effects, scopes, outcomes, origins, extractors, sequence numbers,
amounts and statuses stay as they are. Times stay, become seconds from the first event of
each run (`--times relative`), or go (`--times drop`). Per shell command, whether the
analysis read it in full; per opaque reason, only its family, such as `python` or
`unknown-command` (a family that is no plain lowercase word counts as `other`). The
results: the transfers, the coupling groups with and without the declared channels, and
the violations of `--rules` with the SHA-256 of the rule file.
`ledger.json` gives per run the counts the tables give, the digest of the raw inputs or
"not committed", and the counts of input that the adapter ignored; the name of every
column the package withholds; and, with their counts, what a reader can check only in
part (`not_checkable`) and what the ledger does not count (`not_counted`).
`manifest.json` gives the size and SHA-256 of every file and one package digest over
them, the number to publish in the report.

**What it withholds.** Every column of free text: commands, call arguments and results,
`source_uri`, paths and path prefixes, the attributes of runs and actors, the detail of
footprints (except the flags `is_glob` and `makes_directory`), every annotation (only
counts reach the ledger), the resource limits, the text of the rules and the reasons
themselves. Rows are ordered by pseudonym, not by name; events by sequence number within
a run.

**What a reader can check.** `package-verify` needs no store and no key. It checks every
file digest and the package digest; the schemas; that every row names runs, actors and
events that exist; that the times are those the mode allows; every count of the ledger
and the summary against the tables, and the ledger's account of the columns against the
one of its version; the transfers, recomputed from the tables with the
same scan; the coupling groups, recomputed; and each opening. Each failure is one line
and exit code 1. An opening proves that one name stands behind one pseudonym and says
nothing about any other name.

**Limits.**

- Equal names give equal pseudonyms, so the reader sees how often a name occurs and
  which runs share it. Counts, times and the order of events leak what they leak.
- A transfer through a pattern is checked against its footprints, not recomputed: the
  pattern is a pseudonym too, and a table of the names each pattern matches would leak
  them. The ledger counts these transfers under `not_checkable`. On the SwarmHarm store
  that is 44,209 of 49,480 transfers; on SwarmForm 1,078 of 133,603.
- `stated` in the ledger (input digests, ignored input) is what the store holds; the
  tables cannot confirm it.
- An opening cannot prove that a name is absent: without the key nobody can tell a true
  opening from a false one of another name.
- Adapter names, extractor names and rule ids stay readable. A lab must check them before
  it shares a package: a confidential name among them needs another name first.
- The adapters `atif`, `chat`, `inspect`, `claude-code-session` and `codex-session` count
  part of the input they left out in run attributes, such as tool calls without a mapping or files
  they did not read. The package withholds run attributes, because they can hold paths,
  so these counts are not in it; the ledger names the runs under `not_counted`.
- The digest of public raw inputs links a pseudonymous run to the public run it came from.
- The results are computed on the times the package holds. `--times drop` makes them
  follow the sequence numbers alone, so they differ from those of the store: 49,022
  transfers instead of 49,480 on SwarmHarm, 107,777 instead of 133,603 on SwarmForm.
  `relative` gives the same transfers and coupling groups as `given` on both stores.

**The key.** One key per assessment, in a file that only its owner can read; the commands
refuse a key file that others can read, a package folder that would hold the key, and an
existing key file unless `--replace` is given. The key opens every name of every package
made with it, and packages made with one key can be linked. Keep it with the assessor.

**Input digests.** `ingest` and the `*-pull` commands keep the digest of each run's raw
files as the run annotation `source.digest` (the pulls take it before `--drop-downloads`
deletes the files). Whoever later holds the files checks them with `fieldkit digest
LOCATION`. Stores ingested before this have no digest, and the ledger says so.

Measured on the public stores (Apple M5 Pro laptop), with given times and no rules: the
SwarmHarm package (527 runs, 425,355 footprints) is 5.4 MB and takes 1.8 s to make and
1.0 s to verify; the SwarmForm package (64 runs, 1,092,369 footprints) is 7.9 MB, 2.1 s
and 1.9 s. Their transfers equal, row for row, those that `fieldkit.crossrun.flow` finds in
the store (49,480 and 133,603). A search of each package for every distinct text of its
store (463,109 and 1,425,769 strings) found none outside the words the package keeps by
design (kinds, effects, extractor and adapter names, reason families), apart from hex
strings of 1 to 4 characters that occur by chance inside pseudonyms.

## Development

```sh
uv run ruff check . && uv run ruff format --check .
uv run mypy src
uv run pytest
uv run python scripts/mutate.py tests/mutations/*.json   # every mutation must fail a test

cargo fmt --check && cargo clippy --all-targets -- -D warnings
cargo test
cargo run --release --example scan_transfers -- data/store    # time the scan without Python
```

A spec in `tests/mutations/` lists changes to the code, each with the tests that must fail
on it. `scripts/mutate.py` makes each change, runs those tests, writes the file back, and
names the commit it ran on; it refuses to start while a tracked file differs from that
commit.

## License

MIT. See [LICENSE](LICENSE).
