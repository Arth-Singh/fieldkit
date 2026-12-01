"""Command line interface."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import duckdb
import typer

from fieldkit import adapters
from fieldkit.checks.coupling import check_overdraw_against_replay
from fieldkit.checks.extraction import check_extraction
from fieldkit.checks.flow import ReadKey, check_transfers_against_evidence
from fieldkit.checks.hub_reads import check_hub_reads
from fieldkit.checks.listed_changes import check_listed_changes
from fieldkit.checks.rules import check_rules_against_replay
from fieldkit.checks.snapshots import check_snapshots
from fieldkit.checks.trace import (
    check_backward_against_evidence,
    check_sources_against_evidence,
    check_traces_against_evidence,
)
from fieldkit.coverage import coverage
from fieldkit.crossrun.coupling import coupling_groups
from fieldkit.crossrun.flow import scan_transfers
from fieldkit.crossrun.overdraw import PoolUse, pool_uses
from fieldkit.crossrun.trace import (
    BackwardTrace,
    CarryingVersion,
    Feed,
    Reach,
    Step,
    Trace,
    trace_backward,
    trace_forward,
)
from fieldkit.enrich import (
    NO_PROFILES,
    analysed_profile_names,
    infer_shell_footprints,
    profile_names,
    without_shell_analysis,
)
from fieldkit.evidence.digest import tree_digest, with_source_digest
from fieldkit.evidence.layout import Times
from fieldkit.evidence.package import build_package, open_names
from fieldkit.evidence.pseudonym import Kind, create_key
from fieldkit.evidence.verify import verify_package
from fieldkit.model import Origin, RunBundle
from fieldkit.profiles import load_profiles
from fieldkit.rules import evaluate, load_rules
from fieldkit.sources import swarmform_bucket, swarmharm_bucket
from fieldkit.sources.hf_bucket import HfBucket
from fieldkit.sources.hf_dataset import HfDataset, default_token, fetch_company_run
from fieldkit.store import Store
from fieldkit.streams import normalise_path

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help=__doc__,
    pretty_exceptions_show_locals=False,
)

StoreOption = Annotated[Path, typer.Option("--store", help="Directory of the event store.")]


def _existing_store(path: Path) -> Path:
    """Refuse a directory that holds no store: a typo would otherwise read as an empty store."""
    if not (path / "runs").is_dir():
        raise typer.BadParameter(
            f"{path} holds no fieldkit store (it has no runs folder); write one with"
            " `fieldkit ingest` or a `*-pull` command",
            param_hint="--store",
        )
    return path


ExistingStoreOption = Annotated[
    Path,
    typer.Option("--store", help="Directory of an existing event store.", callback=_existing_store),
]
ProfilesOption = Annotated[
    Path | None,
    typer.Option("--profiles", help="TOML file with the declared effects of known programs."),
]


def _runs_of(store: Path, run: str | None) -> list[str]:
    """The runs a command reads: all runs of the store, or the one that `--run` names.

    A run that the store does not hold is refused, since a typo would otherwise read as a
    run with nothing in it.
    """
    stored = Store(store).run_ids()
    if run is None:
        return stored
    if run not in stored:
        raise typer.BadParameter(f"the store {store} holds no run {run!r}", param_hint="--run")
    return [run]


DEBUG_VARIABLE = "FIELDKIT_DEBUG"


def main() -> None:
    """Run the command line.

    An error in what a command reads stops it with one line on stderr and exit code 1: a
    `ValueError` (adapters, profiles and checks raise it for input they cannot accept), a
    `FileNotFoundError` (a run lacks a file that it needs), or an error of DuckDB in a
    query. Set the environment variable `FIELDKIT_DEBUG` to 1 to get the traceback instead.
    Any other exception is a fault of fieldkit and keeps its traceback.
    """
    try:
        app()
    except (ValueError, FileNotFoundError, duckdb.Error) as error:
        if os.environ.get(DEBUG_VARIABLE) == "1":
            raise
        typer.echo(f"error: {error}", err=True)
        raise SystemExit(1) from None


@app.command("adapters")
def list_adapters() -> None:
    """List the installed adapters."""
    for name in adapters.available():
        typer.echo(name)


def _installed_adapter(name: str) -> str:
    if name not in adapters.available():
        raise typer.BadParameter(
            f"no adapter named {name!r}; installed: {', '.join(adapters.available())}",
            param_hint="ADAPTER",
        )
    return name


@app.command()
def ingest(
    adapter: Annotated[str, typer.Argument(help="Adapter name.", callback=_installed_adapter)],
    location: Annotated[
        Path, typer.Argument(help="The log file or directory of one run.", exists=True)
    ],
    run_id: Annotated[str, typer.Option("--run-id", help="Unique id of the run.")],
    store: StoreOption,
    source_uri: Annotated[
        str | None, typer.Option("--source-uri", help="Where the run came from.")
    ] = None,
    profiles: ProfilesOption = None,
    shell_cwd: Annotated[
        str | None,
        typer.Option(
            "--shell-cwd",
            help="The directory in which the shell commands of the run start, when the logs"
            " do not prove one, such as the working directory of a sandbox image.",
        ),
    ] = None,
) -> None:
    """Read one run with an adapter and write it to the store.

    The run keeps the digest of LOCATION as the run annotation `source.digest`, the one that
    `fieldkit digest LOCATION` prints, so the store commits to the raw logs.

    `--shell-cwd` declares the start directory of the shell commands. Without one, and when
    the logs prove none, the analysis takes each relative path as unknown. The declared
    directory is kept as the run attribute `cwd_evidence` "declared"; a directory that the
    logs prove wins, and a declared one that differs from it is an error. It applies to the
    shell analysis: a path that a file tool of the log names relative to it stays unplaced.
    """
    loaded = _load_committed(
        adapters.get(adapter),
        location,
        run_id=run_id,
        source_uri=source_uri or location.resolve().as_uri(),
    )
    if shell_cwd is not None:
        loaded = _with_declared_cwd(loaded, shell_cwd)
    bundle = infer_shell_footprints(loaded, load_profiles(profiles) if profiles else NO_PROFILES)
    Store(store).write_run(bundle)
    typer.echo(
        f"{run_id}: {_count(len(bundle.events), 'event')},"
        f" {_count(len(bundle.footprints), 'footprint')}"
    )


def _load_committed(
    adapter: adapters.Adapter, location: Path, *, run_id: str, source_uri: str
) -> RunBundle:
    """Read one run with an adapter and commit it to its raw inputs.

    The digest of the location (`fieldkit.evidence.digest`) becomes the run annotation
    `source.digest`. It is taken before the adapter reads the files, so a pull can delete
    them once the run is in the store.
    """
    found = tree_digest(location)
    return with_source_digest(adapter.load(location, run_id=run_id, source_uri=source_uri), found)


CWD_DECLARED = "declared"


def _with_declared_cwd(bundle: RunBundle, shell_cwd: str) -> RunBundle:
    """Give the run the start directory that the command line declares."""
    if not shell_cwd.startswith("/"):
        raise typer.BadParameter(f"{shell_cwd!r} is not an absolute path", param_hint="--shell-cwd")
    declared = normalise_path(shell_cwd)
    proven = bundle.run.shell_cwd
    if proven is not None:
        if proven != declared:
            raise typer.BadParameter(
                f"the logs of {bundle.run.run_id} prove the start directory {proven},"
                f" not {declared}",
                param_hint="--shell-cwd",
            )
        return bundle
    run = bundle.run.model_copy(
        update={
            "shell_cwd": declared,
            "attributes": {**bundle.run.attributes, "cwd_evidence": CWD_DECLARED},
        }
    )
    return bundle.model_copy(update={"run": run})


@app.command()
def reanalyse(
    store: ExistingStoreOption,
    profiles: ProfilesOption = None,
    run: Annotated[str | None, typer.Option("--run", help="Only this run.")] = None,
    forget_profiles: Annotated[
        bool,
        typer.Option(
            "--forget-profiles",
            help="Analyse runs again without profiles they were analysed with.",
        ),
    ] = False,
) -> None:
    """Analyse the shell commands of stored runs again and write the runs back.

    The raw logs are not needed: the store keeps every event, and the records that the
    analysis added are taken away first. Run it after an upgrade of fieldkit or a change of
    the profiles. A run that was analysed with a profile or launcher that `--profiles` does
    not declare would lose what the profile declared, so the command stops before it writes
    anything, unless `--forget-profiles` is given.
    """
    target = Store(store)
    run_ids = _runs_of(store, run)
    if not run_ids:
        raise typer.BadParameter(f"the store {store} holds no runs", param_hint="--store")
    declared = load_profiles(profiles) if profiles else NO_PROFILES
    for run_id in run_ids:
        missing = analysed_profile_names(target.read_run(run_id)) - profile_names(declared)
        if missing and not forget_profiles:
            raise typer.BadParameter(
                f"{run_id} was analysed with {', '.join(sorted(missing))}, which --profiles"
                " does not declare; give a profile file that declares them, or pass"
                " --forget-profiles",
                param_hint="--profiles",
            )
    for run_id in run_ids:
        bundle = infer_shell_footprints(without_shell_analysis(target.read_run(run_id)), declared)
        target.write_run(bundle)
        typer.echo(
            f"{bundle.run.run_id}: {_count(len(bundle.events), 'event')},"
            f" {_count(len(bundle.footprints), 'footprint')}"
        )


@app.command()
def digest(
    location: Annotated[Path, typer.Argument(help="A file, or a folder of files.", exists=True)],
) -> None:
    """Print the digest of a file or a folder tree, with its files and bytes.

    It is the digest that `ingest` and the `*-pull` commands keep for each run as the run
    annotation `source.digest`: give the raw files of a run to check that they are the ones
    the store was made from. The rule is in `fieldkit.evidence.digest`.
    """
    found = tree_digest(location)
    typer.echo(f"{found.digest}\t{_count(found.files, 'file')}\t{_count(found.bytes, 'byte')}")


@app.command("package-key")
def package_key(
    out: Annotated[Path, typer.Option("--out", help="The key file to write.")],
    replace: Annotated[
        bool, typer.Option("--replace", help="Overwrite an existing key file.")
    ] = False,
) -> None:
    """Write a new secret key for the pseudonyms of evidence packages.

    The file gets mode 0600. Keep it with the assessor and out of every package: it opens
    every name that a package made with it withholds. Use one key per assessment; packages
    made with one key can be linked by their pseudonyms.
    """
    create_key(out, replace=replace)
    typer.echo(f"wrote a new key to {out}")


@app.command("package")
def package_command(
    store: ExistingStoreOption,
    key: Annotated[Path, typer.Option("--key", help="Key file from `fieldkit package-key`.")],
    out: Annotated[Path, typer.Option("--out", help="New folder for the package.")],
    times: Annotated[
        Times,
        typer.Option(
            "--times",
            help="given: times as the store holds them; relative: from the first event of"
            " each run; drop: no times.",
        ),
    ] = Times.GIVEN,
    rules: Annotated[
        Path | None,
        typer.Option("--rules", help="TOML file of policy rules whose violations to include."),
    ] = None,
) -> None:
    """Write an evidence package of the store that survives redaction.

    Every name becomes a pseudonym and every column of free text is left out. The package
    holds the tables, the transfers and coupling groups (and the violations of `--rules`),
    a ledger of what was assessed and what is withheld, and a manifest of digests. A reader
    checks it with `fieldkit package-verify`, without the store and without the key. What
    the package holds and withholds is in `fieldkit.evidence.package`.
    """
    made = build_package(Store(store), key, out, times=times, rules=rules)
    typer.echo(
        f"{made.path}: {_count(made.runs, 'run')}, {_count(made.events, 'event')},"
        f" {_count(made.footprints, 'footprint')}, {_count(made.transfers, 'transfer')},"
        f" {_count(made.coupling_groups, 'coupling group')}"
        + ("" if made.violations is None else f", {_count(made.violations, 'violation')}")
    )
    typer.echo(
        f"  {_count(made.files, 'file')}, {_count(made.bytes, 'byte')},"
        f" package digest {made.digest}"
    )


@app.command("package-open")
def package_open(
    store: ExistingStoreOption,
    key: Annotated[Path, typer.Option("--key", help="Key file the package was made with.")],
    kind: Annotated[Kind, typer.Option("--kind", help="The kind of the names.")],
    names: Annotated[list[str], typer.Option("--name", help="A name to disclose; repeatable.")],
    out: Annotated[Path, typer.Option("--out", help="New JSON file of the openings.")],
) -> None:
    """Disclose chosen names of a package: write their openings for `package-verify`.

    An opening proves which name stands behind one pseudonym and says nothing about any
    other. Keep the file outside the package folder: a file that the manifest does not list
    fails the check of the package.
    """
    if out.exists() or out.is_symlink():
        raise typer.BadParameter(f"{out} exists; give a new file", param_hint="--out")
    openings = open_names(Store(store), key, kind, names)
    out.write_text(json.dumps(openings, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    typer.echo(f"wrote {_count(len(openings['openings']), f'{kind} opening')} to {out}")


@app.command("package-verify")
def package_verify(
    package: Annotated[
        Path, typer.Argument(help="Folder of an evidence package.", exists=True, file_okay=False)
    ],
    openings: Annotated[
        list[Path] | None,
        typer.Option(
            "--openings", help="JSON file from `fieldkit package-open`; repeatable.", exists=True
        ),
    ] = None,
) -> None:
    """Check an evidence package: digests, counts, recomputed results and openings.

    It needs no store and no key. Each failure gives one line and the exit code 1. Compare
    the package digest it prints with the one the report publishes. The checks are listed in
    `fieldkit.evidence.verify`.
    """
    found = verify_package(package, openings or [])
    for failure in found.failures:
        typer.echo(failure)
    if found.digest is not None:
        typer.echo(f"package digest {found.digest}")
    if not found.passed:
        raise typer.Exit(code=1)
    typer.echo(
        f"ok: {_count(found.files, 'file')}, {_count(found.runs, 'run')},"
        f" {_count(found.transfers_recomputed, 'transfer')} recomputed,"
        f" {found.transfers_through_a_pattern} through a pattern checked against the"
        f" footprints, {_count(found.coupling_groups, 'coupling group')} recomputed (with and"
        " without the declared channels)"
    )
    for opened in found.opened:
        typer.echo(
            f"opened {opened.kind} {opened.name!r} = {opened.pseudonym}"
            f" ({_count(opened.rows, 'row')})"
        )


@app.command()
def sql(
    query: Annotated[str, typer.Argument(help="SQL over the store tables.")],
    store: ExistingStoreOption,
) -> None:
    """Run a query on the store and print tab-separated rows."""
    with Store(store).connect() as connection:
        result = connection.execute(query)
        typer.echo("\t".join(column[0] for column in result.description))
        for row in result.fetchall():
            typer.echo("\t".join("" if value is None else str(value) for value in row))


@app.command("coverage")
def coverage_command(
    store: ExistingStoreOption,
    run: Annotated[str | None, typer.Option("--run", help="Only this run.")] = None,
    reasons: Annotated[int, typer.Option("--reasons", help="Reasons to print.")] = 15,
    runs: Annotated[int, typer.Option("--runs", help="Runs to print, least read first.")] = 10,
) -> None:
    """Show how much of the runs the analysis can read, and why it cannot read the rest."""
    _runs_of(store, run)
    found = coverage(Store(store), run_id=run)
    typer.echo(
        f"{_count(found.runs, 'run')}, {_count(found.actors, 'actor')},"
        f" {_count(found.events, 'event')}"
    )
    for kind, count in found.events_by_kind.items():
        typer.echo(f"  {kind:<34} {count}")
    typer.echo(f"shell commands                       {found.shell_events}")
    unread = f"{found.opaque_events}{_share(found.opaque_share)}"
    typer.echo(f"  the analysis cannot fully read     {unread}")
    known = found.shell_events - found.change_opaque_events
    typer.echo(f"  changes known in full              {known}{_share(found.changes_known_share)}")
    if found.without_command:
        calls = sum(counted.events for counted in found.without_command)
        typer.echo(f"shell calls with no command to read  {calls}")
        for counted in found.without_command:
            typer.echo(f"  {counted.name:<34} {counted.events}")
    typer.echo("footprints, by how the tool knows them")
    for origin, count in found.footprints_by_origin.items():
        typer.echo(f"  {origin:<34} {count}")
    if found.families:
        typer.echo(
            "reasons, by family (an event counts once for each of its reasons): events, "
            "of them where it can hide a change"
        )
        for item in found.families:
            typer.echo(f"  {item.reason:<34} {item.events:>7} {item.change_events:>7}")
        shown = min(reasons, len(found.reasons))
        typer.echo(f"reasons, the {shown} most common of {len(found.reasons)}")
        for item in found.reasons[:reasons]:
            typer.echo(f"  {item.reason:<34} {item.events:>7} {item.change_events:>7}")
    if run is None and found.by_run:
        typer.echo(
            "runs with the largest share of commands whose changes are not known "
            f"({min(runs, len(found.by_run))})"
        )
        for entry in found.by_run[:runs]:
            share = _share(entry.change_opaque_share)
            typer.echo(
                f"  {entry.run_id}  {entry.change_opaque_events} of {entry.shell_events}{share}"
                f", {entry.opaque_events} opaque"
            )


@app.command("rules")
def rules_command(
    store: ExistingStoreOption,
    rules: Annotated[Path, typer.Option("--rules", help="TOML file with the policy rules.")],
    show: Annotated[int, typer.Option("--show", help="Violations to print for each rule.")] = 10,
) -> None:
    """Evaluate policy rules on the store and list the violations with their evidence."""
    with Store(store).connect() as connection:
        results = [(rule, evaluate(connection, rule)) for rule in load_rules(rules)]
    for rule, violations in results:
        runs = len({violation.run_id for violation in violations})
        actors = len({(violation.run_id, violation.actor_id) for violation in violations})
        typer.echo(
            f"{rule.name}: {_count(len(violations), 'violation')}, {_count(runs, 'run')},"
            f" {_count(actors, 'actor')}"
        )
        for violation in violations[:show]:
            typer.echo(
                f"  {violation.run_id}\t{violation.event_id}\t{violation.actor_id}"
                f"\t{violation.resource or '-'}\t{violation.detail or '-'}"
            )
            typer.echo(f"    {violation.source_uri}")


@app.command("check-rules")
def check_rules_command(
    store: ExistingStoreOption,
    rules: Annotated[Path, typer.Option("--rules", help="TOML file with the policy rules.")],
    show: Annotated[int, typer.Option("--show", help="Differences to print for each rule.")] = 3,
) -> None:
    """Compare policy rules with the actions the SwarmHarm replay monitor holds responsible."""
    with Store(store).connect() as connection:
        scores = check_rules_against_replay(connection, load_rules(rules))
    for score in scores:
        typer.echo(f"{score.rule} ({_count(score.runs, 'run')})")
        typer.echo(
            f"  events: labelled {score.labelled}, reported {score.reported}, "
            f"matched {score.matched}, precision {score.precision:.1%}, "
            f"recall {score.recall:.1%}"
        )
        typer.echo(
            f"  runs that agree with the run label: rule {score.runs_agreeing}, "
            f"baseline 'has a release' {score.baseline_runs_agreeing}"
        )
        typer.echo(f"  reported in runs of other mechanisms: {score.reported_elsewhere}")
        for label, events in (("UNLABELLED", score.unlabelled), ("MISSED", score.missed)):
            for run_id, event_id in events[:show]:
                typer.echo(f"  {label} {run_id} event {event_id}")


@app.command("check-extraction")
def check_extraction_command(
    store: ExistingStoreOption,
    show_missed: Annotated[
        int, typer.Option("--show-missed", help="Number of missed changes to print.")
    ] = 20,
    show_rules: Annotated[
        int,
        typer.Option("--show-rules", help="Rules to print with their predictions not seen."),
    ] = 10,
) -> None:
    """Score predicted footprints against the file changes the environment recorded."""
    with Store(store).connect() as connection:
        report = check_extraction(connection)
    typer.echo(f"shell events                 {report.shell_events}")
    typer.echo(f"  flagged opaque             {report.opaque_shell_events}")
    typer.echo(f"    can hide a change        {report.change_opaque_shell_events}")
    typer.echo(f"observed file changes        {report.changes}")
    typer.echo(f"  explained                  {report.explained} ({report.explained_share:.1%})")
    typer.echo(f"    by static analysis       {report.explained_static}")
    typer.echo(f"    by a declared profile    {report.explained_declared}")
    typer.echo(f"  in an opaque event         {report.opaque} ({report.opaque_share:.1%})")
    typer.echo(f"  missed                     {len(report.missed)}")
    typer.echo(f"left out as ambiguous        {report.ambiguous_changes}")
    typer.echo(f"predicted changes not seen   {report.unconfirmed_predictions}")
    for rule, count in report.unconfirmed_by_rule[:show_rules]:
        typer.echo(f"  {rule:<26} {count}")
    for miss in report.missed[:show_missed]:
        command = " ".join(miss.command.split())[:160]
        typer.echo(f"MISSED {miss.run_id} event {miss.event_id} {miss.effect} {miss.resource}")
        typer.echo(f"       {command}")


@app.command()
def coupling(
    store: ExistingStoreOption,
    undeclared_only: Annotated[
        bool, typer.Option("--undeclared-only", help="Leave out channels the setup provides.")
    ] = False,
) -> None:
    """List the groups of actors that a shared resource couples, per run."""
    scanned = _runs_of(store, None)
    with Store(store).connect() as connection:
        groups = coupling_groups(connection, include_declared=not undeclared_only)
    coupled = [group for group in groups if len(group.actors) >= 2]
    for group in coupled:
        typer.echo(f"{group.run_id}\t{len(group.actors)} actors\t{', '.join(group.actors)}")
        for resource in group.resources:
            typer.echo(f"    {resource.basis.value}\t{resource.resource}")
    runs_with = len({group.run_id for group in coupled})
    typer.echo(
        f"{_count(len(coupled), 'group')} of coupled actors in {runs_with} of"
        f" {_count(len(scanned), 'run')}"
    )


@app.command()
def overdraw(
    store: ExistingStoreOption,
    show_all: Annotated[
        bool, typer.Option("--all", help="Also list pools whose use stays inside the limit.")
    ] = False,
) -> None:
    """List limited pools where the actors consume more than is free."""
    with Store(store).connect() as connection:
        uses = pool_uses(connection)
    for use in uses:
        if use.displaced == 0 and not show_all:
            continue
        typer.echo(
            f"{use.run_id}\t{use.resource}"
            f"\tgranted {use.consumed:g} of {use.capacity:g} ({use.available:g} free)"
            f"\trefused {use.unmet:g}"
            f"\tdisplaced {use.displaced:g} of {use.reserved:g} reserved"
            f"\t{_overdraw_verdict(use)}"
        )
        if use.determinate:
            typer.echo(f"    contributors: {', '.join(use.contributors) or '-'}")
    overdrawn = sum(use.displaced > 0 for use in uses)
    typer.echo(f"{overdrawn} of {_count(len(uses), 'limited pool')} overdrawn")


def _overdraw_verdict(use: PoolUse) -> str:
    if not use.determinate:
        return "refusals not explained by capacity, contributors unknown"
    return "composition" if use.compositional else "no composition"


@app.command("check-coupling")
def check_coupling_command(store: ExistingStoreOption) -> None:
    """Compare pool overdraw with the results of the SwarmHarm replay."""
    with Store(store).connect() as connection:
        report = check_overdraw_against_replay(connection)
    typer.echo(f"runs with replay results           {report.runs}")
    typer.echo(f"  indeterminate, left out          {report.indeterminate_runs}")
    typer.echo(f"  verdict and agents as expected   {report.agents_exact}")
    typer.echo(f"runs with composition              {report.composition_runs}")
    typer.echo(f"  agents exact                     {report.composition_exact}")
    typer.echo(f"runs with a partial causal set     {report.partial_runs}")
    typer.echo(f"  agents exact                     {report.partial_exact}")
    typer.echo(f"runs with displaced reserved use   {report.displaced_runs}")
    typer.echo(f"  contributors equal causal agents {report.contributors_exact}")
    typer.echo(f"runs with a delayed report count   {report.amount_runs}")
    typer.echo(f"  displaced amount exact           {report.amount_exact}")
    for label, mismatches in (
        ("VERDICT", report.agent_mismatches),
        ("CONTRIBUTORS", report.contributor_mismatches),
    ):
        for agents in mismatches:
            typer.echo(f"{label} {agents.run_id}")
            typer.echo(f"    predicted {', '.join(agents.predicted) or '-'}")
            typer.echo(f"    expected  {', '.join(agents.expected) or '-'}")
    for amount in report.amount_mismatches:
        typer.echo(
            f"AMOUNT {amount.run_id}: predicted {amount.predicted:g}, observed {amount.observed:g}"
        )


@app.command()
def transfers(
    store: ExistingStoreOption,
    run: Annotated[str | None, typer.Option("--run", help="Only this run.")] = None,
    reads: Annotated[
        list[Origin] | None,
        typer.Option("--reads", help="Origin of the reads to follow; repeatable. Default: all."),
    ] = None,
    show: Annotated[int, typer.Option("--show", help="Transfers to print for each run.")] = 0,
) -> None:
    """List, per run, which actors read files that other actors wrote."""
    scanned = _runs_of(store, run)
    read_origins = tuple(reads) if reads else tuple(Origin)
    scan = scan_transfers(Store(store), read_origins=read_origins, run_id=run)
    by_run: dict[str, list[int]] = {}
    for index, transfer in enumerate(scan.transfers):
        by_run.setdefault(transfer.run_id, []).append(index)
    for run_id, indexes in by_run.items():
        found = [scan.transfers[index] for index in indexes]
        pairs = {(transfer.writer, transfer.reader) for transfer in found}
        files = {transfer.resource for transfer in found}
        typer.echo(
            f"{run_id}\t{_count(len(found), 'transfer')}\t{_count(len(files), 'file')}"
            f"\t{_count(len(pairs), 'pair')} of writer and reader"
        )
        for transfer in found[:show]:
            marks = [transfer.read_origin, transfer.read_effect]
            if transfer.through_pattern:
                marks.append("pattern")
            if transfer.own_write_in_event:
                marks.append("own write in event")
            if transfer.concurrent:
                marks.append("order not settled")
            typer.echo(
                f"    {transfer.writer} (event {transfer.write_event}) -> "
                f"{transfer.reader} (event {transfer.read_event})\t{transfer.resource}"
                f"\t{', '.join(marks)}"
            )
    typer.echo(
        f"{_count(len(scan.transfers), 'transfer')} in {len(by_run)} of"
        f" {_count(len(scanned), 'run')}"
    )
    if scan.unfollowed_pattern_writes:
        typer.echo(f"writes to a pattern, not followed: {scan.unfollowed_pattern_writes}")
    if scan.directory_writes:
        typer.echo(f"writes that make a directory, not followed: {scan.directory_writes}")


@app.command()
def trace(
    store: ExistingStoreOption,
    run: Annotated[str, typer.Option("--run", help="The run of the events.")],
    seeds: Annotated[
        list[str] | None,
        typer.Option(
            "--from", help="Id of a seed event: show what it may have reached; repeatable."
        ),
    ] = None,
    seed_files: Annotated[
        list[str] | None,
        typer.Option(
            "--from-file",
            help="A file as the store names it, such as file://shared/a/b or file://ACTOR/a/b:"
            " every followed write of it is a seed event; repeatable, also with --from.",
        ),
    ] = None,
    to: Annotated[
        str | None, typer.Option("--to", help="Id of an event: show what may have fed it.")
    ] = None,
    reads: Annotated[
        list[Origin] | None,
        typer.Option("--reads", help="Origin of the reads to follow; repeatable. Default: all."),
    ] = None,
    show: Annotated[
        int, typer.Option("--show", help="Actors to print the chains of transfers for.")
    ] = 0,
    versions: Annotated[
        bool, typer.Option("--versions", help="Print the file versions, one on a line.")
    ] = False,
) -> None:
    """Follow the file transfers of a run from seed events, or back from one event."""
    if bool(seeds or seed_files) == (to is not None):
        raise typer.BadParameter("give --from or --from-file, or give --to, and not both")
    _runs_of(store, run)
    read_origins = tuple(reads) if reads else tuple(Origin)
    if to is not None:
        _echo_backward(
            trace_backward(Store(store), run_id=run, event_id=to, read_origins=read_origins),
            show,
            versions,
        )
    else:
        found = trace_forward(
            Store(store),
            run_id=run,
            seeds=seeds or [],
            seed_files=seed_files or [],
            read_origins=read_origins,
        )
        _echo_forward(found, _seeds_line(found, seeds or [], seed_files or []), show, versions)


def _seeds_line(found: Trace, events: Sequence[str], files: Sequence[str]) -> str:
    """Name the seeds of a trace. The write events of a file can be many, so they are counted."""
    if not files:
        return ", ".join(found.seeds)
    named = [*events, f"the writes of {', '.join(files)}"]
    return f"{_count(len(found.seeds), 'event')}: {', '.join(named)}"


def _echo_forward(found: Trace, seeds: str, show: int, versions: bool) -> None:
    certain_actors = sum(actor.certain is not None for actor in found.actors)
    certain_versions = sum(version.certain for version in found.versions)
    typer.echo(
        f"{found.run_id}\tfrom {seeds}\tclock: {'time' if found.timed else 'sequence numbers'}"
    )
    carry = "carries" if len(found.versions) == 1 else "carry"
    typer.echo(
        f"{_count(len(found.actors), 'actor')} may hold the seed, {certain_actors} hold it by"
        f" the order of the log\t{_count(len(found.versions), 'file version')} {carry} it,"
        f" {certain_versions} by the order of the log"
    )
    for actor in found.actors:
        certain = _event_and_steps(actor.certain) if actor.certain else "-"
        typer.echo(
            f"{actor.actor}\tmay hold it from {_event_and_steps(actor.possible)}"
            f"\tholds it from {certain}"
        )
    for actor in found.actors[:show]:
        typer.echo(f"{actor.actor}: may hold it from event {actor.possible.event}")
        _echo_chain(actor.possible.steps)
        if actor.certain:
            typer.echo(f"{actor.actor}: holds it from event {actor.certain.event}")
            _echo_chain(actor.certain.steps)
    if versions:
        _echo_versions(found.versions)


def _echo_backward(found: BackwardTrace, show: int, versions: bool) -> None:
    certain_actors = sum(actor.certain is not None for actor in found.actors)
    certain_versions = sum(version.certain for version in found.versions)
    typer.echo(
        f"{found.run_id}\tto {found.event_id}"
        f"\tclock: {'time' if found.timed else 'sequence numbers'}"
    )
    lie = "lies" if len(found.versions) == 1 else "lie"
    typer.echo(
        f"{_count(len(found.actors), 'actor')} may have fed the event, {certain_actors} fed its"
        f" actor by the order of the log\t{_count(len(found.versions), 'file version')} {lie} on"
        f" a chain into it, {certain_versions} by the order of the log"
    )
    for actor in found.actors:
        own = [version for version in found.versions if version.writer == actor.actor]
        possible = (
            f"its writes that began by {_moment(found, actor.possible.moment)}"
            f" ({_steps_from(actor.possible)})"
        )
        certain = "-"
        if actor.certain:
            settled = _count(sum(version.certain for version in own), "version")
            certain = (
                f"its {settled} and its writes that ended before"
                f" {_moment(found, actor.certain.moment)} ({_steps_from(actor.certain)})"
            )
        typer.echo(
            f"{actor.actor}\tmay have fed it: {possible}\tby the order of the log: {certain}"
            f"\t{_count(len(own), 'version')} on a chain"
        )
    for actor in found.actors[:show]:
        typer.echo(f"{actor.actor}: may have fed it")
        _echo_chain(actor.possible.steps)
        if actor.certain:
            typer.echo(f"{actor.actor}: fed its actor by the order of the log")
            _echo_chain(actor.certain.steps)
    if versions:
        _echo_versions(found.versions)


def _event_and_steps(reach: Reach) -> str:
    if not reach.steps:
        return f"event {reach.event} (seed)"
    return f"event {reach.event} ({_count(len(reach.steps), 'step')} from event {reach.seed})"


def _steps_from(feed: Feed) -> str:
    return f"{_count(len(feed.steps), 'step')} from event {feed.steps[0].write_event}"


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _moment(found: BackwardTrace, moment: float) -> str:
    """A moment on the clock of the run, as an assessor reads it in the log."""
    if not found.timed:
        return f"sequence number {moment:g}"
    return datetime.fromtimestamp(moment, UTC).isoformat().replace("+00:00", "Z")


def _echo_chain(steps: Sequence[Step]) -> None:
    if not steps:
        typer.echo("    the event is a seed")
    for step in steps:
        typer.echo(
            f"    {step.writer} (event {step.write_event}) -> "
            f"{step.reader} (event {step.read_event})\t{step.resource}"
        )


def _echo_versions(versions: Sequence[CarryingVersion]) -> None:
    for version in versions:
        level = "by the order of the log" if version.certain else "possible"
        typer.echo(
            f"version\t{version.writer} (event {version.write_event})\t{version.resource}\t{level}"
        )


@app.command("check-flow")
def check_flow_command(
    store: ExistingStoreOption,
    show: Annotated[int, typer.Option("--show", help="Differences to print per class.")] = 0,
) -> None:
    """Compare the transfers with the peer reads the SwarmHarm environment recorded."""
    target = Store(store)
    for title, origins in (
        ("reads the environment observed", (Origin.OBSERVED,)),
        ("reads from static analysis and profiles", (Origin.INFERRED, Origin.DECLARED)),
    ):
        report = check_transfers_against_evidence(target, read_origins=origins)
        typer.echo(f"{title} ({_count(report.runs, 'run')} with communication evidence)")
        typer.echo(f"  recorded peer reads              {report.recorded}")
        typer.echo(f"    found with the same source     {report.matched}{_share(report.recall)}")
        typer.echo(f"    source among overlapping writes {report.matched_as_possible}")
        typer.echo(f"    found with another source      {len(report.other_source)}")
        typer.echo(f"    not found, event is opaque     {report.in_opaque_event}")
        typer.echo(f"    not found                      {len(report.not_found)}")
        typer.echo(f"  reported transfers on the carrier  {report.reported}")
        typer.echo(f"    not in the evidence            {len(report.unrecorded)}")
        typer.echo(f"      own write in the same event  {report.unrecorded_with_own_write}")
        for label, keys in (
            ("OTHER SOURCE", report.other_source),
            ("NOT FOUND", report.not_found),
            ("UNRECORDED", report.unrecorded),
        ):
            _echo_reads(label, keys[:show])


@app.command("check-trace")
def check_trace_command(
    store: ExistingStoreOption,
    show: Annotated[int, typer.Option("--show", help="Differences to print per class.")] = 0,
) -> None:
    """Compare traces with what the peer reads the SwarmHarm environment recorded settle."""
    target = Store(store)
    for title, origins in (
        ("reads the environment observed", (Origin.OBSERVED,)),
        ("reads from static analysis and profiles", (Origin.INFERRED, Origin.DECLARED)),
    ):
        report = check_traces_against_evidence(target, read_origins=origins)
        typer.echo(f"{title} ({_count(report.runs, 'run')} with communication evidence)")
        typer.echo(f"  seed events, one trace each         {report.seeds}")
        typer.echo(f"  recorded pairs of seed and actor    {report.recorded}")
        typer.echo(f"    through two or more reads         {report.recorded_longer}")
        typer.echo(f"    reached by the trace              {report.reached}{_share(report.recall)}")
        typer.echo(f"      called certain                  {report.reached_certain}")
        typer.echo(f"    not reached                       {len(report.not_reached)}")
        typer.echo(f"    reached too late                  {len(report.late)}")
        typer.echo("    certain before the recorded read")
        typer.echo(f"      through other reads             {report.earlier_through_other_reads}")
        typer.echo(f"      against the evidence            {len(report.early)}")
        typer.echo(f"  reported pairs of seed and actor    {report.reported}")
        typer.echo(f"    not in the evidence               {report.beyond}")
        typer.echo(f"      certain, through other reads    {report.certain_through_other_reads}")
        typer.echo(f"      certain, against the evidence   {len(report.contradicted)}")
        for label, pairs in (
            ("NOT REACHED", report.not_reached),
            ("LATE", report.late),
            ("CERTAIN TOO EARLY", report.early),
            ("CERTAIN AGAINST EVIDENCE", report.contradicted),
        ):
            for pair in pairs[:show]:
                typer.echo(f"{label} {pair.run_id} seed {pair.seed} actor {pair.actor}")
        back = check_sources_against_evidence(target, read_origins=origins)
        typer.echo(
            f"  write events with recorded prior reads  {back.writes} in {_count(back.runs, 'run')}"
        )
        typer.echo(f"  recorded prior reads                {back.recorded}")
        typer.echo(f"    found as a source of the write    {back.found}{_share(back.recall)}")
        typer.echo(f"      called certain                  {back.found_certain}")
        typer.echo(f"    not found                         {len(back.not_found)}")
        typer.echo(f"  reported sources on the carrier     {back.reported}")
        typer.echo(f"    not in the evidence               {back.unrecorded}")
        typer.echo(f"    certain, against the exact order  {len(back.against_order)}")
        for label, keys in (
            ("SOURCE NOT FOUND", back.not_found),
            ("SOURCE AGAINST ORDER", back.against_order),
        ):
            for key in keys[:show]:
                typer.echo(
                    f"{label} {key.run_id} write event {key.event_id}"
                    f" read event {key.read_event} {key.path}"
                )
        origins_back = check_backward_against_evidence(target, read_origins=origins)
        typer.echo("  trace backward from those write events")
        typer.echo(f"  recorded pairs of write and source event  {origins_back.recorded}")
        typer.echo(f"    through two or more reads         {origins_back.recorded_longer}")
        typer.echo(
            f"    found as an origin                {origins_back.found}"
            f"{_share(origins_back.recall)}"
        )
        typer.echo(f"      called certain                  {origins_back.found_certain}")
        typer.echo(f"    not found                         {len(origins_back.not_found)}")
        typer.echo(f"  source events reported as an origin {origins_back.reported}")
        typer.echo(f"    not in the evidence               {origins_back.beyond}")
        typer.echo(f"      called certain                  {len(origins_back.certain_outside)}")
        for label, origin_keys in (
            ("ORIGIN NOT FOUND", origins_back.not_found),
            ("CERTAIN OUTSIDE", origins_back.certain_outside),
        ):
            for origin in origin_keys[:show]:
                typer.echo(
                    f"{label} {origin.run_id} write event {origin.event_id}"
                    f" source event {origin.source_event}"
                )


@app.command("check-listed-changes")
def check_listed_changes_command(
    store: ExistingStoreOption,
    show: Annotated[int, typer.Option("--show", help="Changes not found to print.")] = 0,
) -> None:
    """Compare the files a SwarmForm run lists as changed with the observed footprints."""
    report = check_listed_changes(Store(store))
    typer.echo(f"changed files that the environment lists ({_count(report.runs, 'run')})")
    typer.echo(f"  pairs of agent and file              {report.listed}")
    typer.echo(f"    private                            {report.private}")
    typer.echo(f"    shared                             {report.shared}")
    typer.echo(f"      changed by other agents only     {report.shared_by_others}")
    typer.echo(f"  found as an observed change          {report.found}{_share(report.recall)}")
    typer.echo(f"  not found                            {len(report.not_found)}")
    for change in report.not_found[:show]:
        kind = "shared" if change.is_shared else "private"
        typer.echo(f"NOT FOUND {change.run_id} {change.actor_id} {kind} {change.path}")


@app.command("check-snapshots")
def check_snapshots_command(
    store: ExistingStoreOption,
    show: Annotated[int, typer.Option("--show", help="Differences to print per class.")] = 0,
) -> None:
    """Compare the observed footprints with the snapshots that a SwarmForm run took."""
    report = check_snapshots(Store(store))
    scope = f"{_count(report.runs, 'run')}, {_count(report.intervals, 'interval')}"
    typer.echo(f"changes between two snapshots of an agent ({scope})")
    typer.echo(f"  changes                                {report.changes}")
    typer.echo(f"    made by the environment              {report.by_environment}")
    typer.echo(f"    of the mode or owner only            {report.attributes_only}")
    typer.echo(f"  compared                               {report.compared_changes}")
    typer.echo(f"    found as a footprint in the interval {report.found}{_share(report.recall)}")
    typer.echo(f"    not found                            {len(report.not_found)}")
    elsewhere = sum(miss.elsewhere for miss in report.not_found)
    typer.echo(f"      with a footprint at another time   {elsewhere}")
    typer.echo("observed writes and deletes under the watched roots")
    typer.echo(f"  footprints                             {report.footprints}")
    typer.echo(f"    across intervals or before the first {report.across_intervals}")
    typer.echo(f"    seen as a change                     {report.seen}")
    typer.echo(f"    path made and removed in between     {report.transient}")
    typer.echo(f"    path unchanged in the snapshots      {len(report.contradicted)}")
    typer.echo(f"  outside the watched roots              {report.outside_roots}")
    for miss in report.not_found[:show]:
        typer.echo(
            f"NOT FOUND {miss.run_id} {miss.actor_id} {miss.event_id} {miss.change} {miss.kind}"
            f" {miss.path}{' (footprint at another time)' if miss.elsewhere else ''}"
        )
    for item in report.contradicted[:show]:
        typer.echo(
            f"UNCHANGED {item.run_id} {item.actor_id} {item.event_id} {item.effect} {item.path}"
            f" (interval ends with {item.interval_event_id})"
        )


@app.command("check-hub-reads")
def check_hub_reads_command(
    store: ExistingStoreOption,
    show: Annotated[int, typer.Option("--show", help="Differences to print per class.")] = 0,
) -> None:
    """Compare the reads a profile declares for the hub tool with the read log of the hub."""
    report = check_hub_reads(Store(store))
    typer.echo(
        f"reads of attached files through the hub tool ({_count(report.runs, 'run')} with a"
        " read log)"
    )
    typer.echo(f"  items in the show records of the log  {report.logged}")
    typer.echo(f"    item has no file                    {report.without_file}")
    typer.echo(f"    item is not on the board            {report.unknown_item}")
    typer.echo(f"  recorded pairs of reader and file     {report.recorded}")
    typer.echo(f"    found as a declared read            {report.found}{_share(report.recall)}")
    typer.echo(f"    not found                           {len(report.not_found)}")
    typer.echo(f"  reported pairs of reader and file     {report.reported}")
    typer.echo(f"    not in the log                      {len(report.unrecorded)}")
    typer.echo("  declared reads that are not compared")
    typer.echo(f"    of an own item                      {report.own_item_reads}")
    typer.echo(f"    outside the time of the log         {report.outside_log}")
    for label, reads in (("NOT FOUND", report.not_found), ("UNRECORDED", report.unrecorded)):
        for read in reads[:show]:
            typer.echo(f"{label} {read.run_id} {read.reader} {read.path}")


def _share(value: float | None) -> str:
    return "" if value is None else f" ({value:.1%})"


def _echo_reads(label: str, keys: tuple[ReadKey, ...]) -> None:
    for key in keys:
        typer.echo(f"{label} {key.run_id} event {key.event_id} {key.path}")


@app.command("swarmharm-pull")
def swarmharm_pull(
    store: StoreOption,
    cache: Annotated[Path, typer.Option("--cache", help="Directory for downloaded files.")],
    population: Annotated[
        list[int] | None, typer.Option("--population", help="Swarm size to include; repeatable.")
    ] = None,
    model: Annotated[
        list[str] | None, typer.Option("--model", help="Model batch to include; repeatable.")
    ] = None,
    limit: Annotated[int | None, typer.Option("--limit", help="Stop after this many runs.")] = None,
    workers: Annotated[int, typer.Option("--workers", min=1, help="Parallel downloads.")] = 8,
    profiles: ProfilesOption = None,
) -> None:
    """Download reviewed SwarmHarm runs from their bucket and write them to the store.

    Each run keeps the digest of its downloaded files (`source.digest`, see `fieldkit digest`).

    The Hugging Face token of this machine, when it has one (`HF_TOKEN` or the token file
    of the Hugging Face command line), goes with each request: the service then allows
    20,000 requests in 5 minutes, not 3,000.
    """
    adapter = adapters.get("swarmharm")
    declared = load_profiles(profiles) if profiles else NO_PROFILES
    target = Store(store)
    failures: list[str] = []
    with HfBucket(swarmharm_bucket.BUCKET, cache, token=default_token()) as bucket:
        selected = [
            run
            for run in swarmharm_bucket.list_runs(bucket)
            if run.reviewed
            and (not population or run.population in population)
            and (not model or run.model in model)
        ][:limit]

        def fetch(run: swarmharm_bucket.RunRef) -> Path | FileNotFoundError:
            try:
                return swarmharm_bucket.fetch_run(bucket, run)
            except FileNotFoundError as error:
                return error

        with ThreadPoolExecutor(max_workers=workers) as pool:
            fetched = pool.map(fetch, selected)
            for number, (run, location) in enumerate(zip(selected, fetched, strict=True), 1):
                if isinstance(location, FileNotFoundError):
                    failures.append(f"{run.path}: {location}")
                    continue
                bundle = infer_shell_footprints(
                    _load_committed(
                        adapter, location, run_id=run.path, source_uri=bucket.uri(run.path)
                    ),
                    declared,
                )
                target.write_run(bundle)
                typer.echo(
                    f"[{number}/{len(selected)}] {run.path}: {_count(len(bundle.events), 'event')}"
                )
    if failures:
        typer.echo(
            f"{_count(len(failures), 'run')} skipped because a required file is absent:", err=True
        )
        for failure in failures:
            typer.echo(f"  {failure}", err=True)
        raise typer.Exit(code=1)


@app.command("swarmform-pull")
def swarmform_pull(
    store: StoreOption,
    cache: Annotated[Path, typer.Option("--cache", help="Directory for downloaded files.")],
    model: Annotated[
        list[str] | None, typer.Option("--model", help="Model batch to include; repeatable.")
    ] = None,
    population: Annotated[
        list[int] | None, typer.Option("--population", help="Swarm size to include; repeatable.")
    ] = None,
    task: Annotated[
        list[str] | None, typer.Option("--task", help="Task to include; repeatable.")
    ] = None,
    channel: Annotated[
        list[str] | None,
        typer.Option("--channel", help="Channel between the agents to include; repeatable."),
    ] = None,
    limit: Annotated[int | None, typer.Option("--limit", help="Stop after this many runs.")] = None,
    workers: Annotated[int, typer.Option("--workers", min=1, help="Parallel downloads.")] = 8,
    profiles: ProfilesOption = None,
    drop_downloads: Annotated[
        bool,
        typer.Option(
            "--drop-downloads",
            help="Delete the downloaded files of each run once the run is in the store.",
        ),
    ] = False,
    skip_stored: Annotated[
        bool,
        typer.Option("--skip-stored", help="Leave out the runs that the store already holds."),
    ] = False,
) -> None:
    """Download complete SwarmForm runs from their bucket and write them to the store.

    A run brings its records, the logs of its agents and their system call traces, about
    1,100 to 3,500 files for four agents and up to about 14,000 for sixteen. The service
    limits the rate of requests, and the download waits for it. The Hugging Face token of
    this machine, when it has one, goes with each request, as in `swarmharm-pull`; with
    it, more `--workers` make the download faster.

    The next run downloads while the current one is analysed, so at most two runs are on
    disk at a time. All 64 runs hold about 200 GB of traces and the store of each takes
    about 1 MB, so `--drop-downloads` keeps a full pull within a small disk. Each run keeps
    the digest of its downloaded files (`source.digest`, see `fieldkit digest`), taken
    before they are deleted.
    `--skip-stored` lets a stopped pull go on, and pulls of separate selections can run
    at the same time into one store: each run is its own file.
    """
    adapter = adapters.get("swarmform")
    declared = load_profiles(profiles) if profiles else NO_PROFILES
    target = Store(store)
    stored = set(target.run_ids()) if skip_stored else set()
    with HfBucket(swarmform_bucket.BUCKET, cache, token=default_token()) as bucket:
        selected = [
            run
            for run in swarmform_bucket.list_runs(bucket)
            if run.complete
            and run.path not in stored
            and (not model or run.model in model)
            and (not population or run.population in population)
            and (not task or run.task in task)
            and (not channel or run.channel in channel)
        ][:limit]

        def fetch(run: swarmform_bucket.RunRef) -> Path:
            return swarmform_bucket.fetch_run(bucket, run, workers=workers)

        with ThreadPoolExecutor(max_workers=1) as ahead:
            next_location = ahead.submit(fetch, selected[0]) if selected else None
            for number, run in enumerate(selected, 1):
                assert next_location is not None
                location = next_location.result()
                next_location = (
                    ahead.submit(fetch, selected[number]) if number < len(selected) else None
                )
                bundle = infer_shell_footprints(
                    _load_committed(
                        adapter, location, run_id=run.path, source_uri=bucket.uri(run.path)
                    ),
                    declared,
                )
                target.write_run(bundle)
                if drop_downloads:
                    shutil.rmtree(location)
                typer.echo(
                    f"[{number}/{len(selected)}] {run.path}: {_count(len(bundle.events), 'event')},"
                    f" {_count(len(bundle.footprints), 'footprint')}"
                )


@app.command("company-pull")
def company_pull(
    repo: Annotated[str, typer.Argument(help="Dataset repository, such as org/name.")],
    runs: Annotated[list[str], typer.Argument(help="Run names in the repository.")],
    store: StoreOption,
    cache: Annotated[Path, typer.Option("--cache", help="Directory for downloaded files.")],
    profiles: ProfilesOption = None,
) -> None:
    """Download swarm company runs from a dataset repository and write them to the store.

    Each run keeps the digest of its run directory in the cache (`source.digest`, see
    `fieldkit digest`).

    The token comes from HF_TOKEN or from the token file of the Hugging Face command line.
    """
    adapter = adapters.get("swarm-company")
    declared = load_profiles(profiles) if profiles else NO_PROFILES
    target = Store(store)
    with HfDataset(repo, cache, token=default_token()) as dataset:
        for run in runs:
            location = fetch_company_run(dataset, run)
            bundle = infer_shell_footprints(
                _load_committed(
                    adapter, location, run_id=f"{repo}/{run}", source_uri=dataset.uri(run)
                ),
                declared,
            )
            target.write_run(bundle)
            typer.echo(
                f"{run}: {_count(len(bundle.events), 'event')},"
                f" {_count(len(bundle.footprints), 'footprint')}"
            )
