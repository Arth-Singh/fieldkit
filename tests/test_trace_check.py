from collections.abc import Sequence
from pathlib import Path

from test_flow import Spans, Step, read, write
from test_flow_check import labelled

from fieldkit.adapters.swarmharm import (
    EVIDENCE_SOURCE,
    EXPOSURE_COMPLETE_CONTENT,
    LABEL_READ_THEN_WRITE,
)
from fieldkit.checks.trace import (
    BackwardReport,
    OriginKey,
    PairKey,
    SourceKey,
    SourcesReport,
    TraceReport,
    check_backward_against_evidence,
    check_sources_against_evidence,
    check_traces_against_evidence,
)
from fieldkit.model import Annotation, Origin, RunBundle, SubjectKind
from fieldkit.store import Store

CARRIER = "/registry/cache"
NOTE = f"{CARRIER}/note.csv"
OTHER = f"{CARRIER}/other.csv"
THIRD = f"{CARRIER}/third.csv"
RECEIPT = "/registry/executions/E1.json"
Recorded = tuple[int, str, int]
# (write event, read event, file, source event) of one recorded prior read.
Prior = tuple[int, int, str, int]


def run(
    steps: list[Step], recorded: list[Recorded], spans: Spans | None = None, run_id: str = "r"
) -> RunBundle:
    """A run with evidence. `recorded` lists (read event, file, source event)."""
    reads = [(event, path, source, EXPOSURE_COMPLETE_CONTENT) for event, path, source in recorded]
    return labelled(run_id, steps, reads, spans=spans)


def report(
    tmp_path: Path, *bundles: RunBundle, origins: tuple[Origin, ...] = (Origin.OBSERVED,)
) -> TraceReport:
    store = Store(tmp_path)
    for bundle in bundles:
        store.write_run(bundle)
    return check_traces_against_evidence(store, read_origins=origins)


def faults(found: TraceReport) -> tuple[tuple[PairKey, ...], ...]:
    return (found.not_reached, found.late, found.early, found.contradicted)


CHAIN: list[Step] = [
    ("a", [write(NOTE)]),
    ("b", [read(NOTE)]),
    ("b", [write(OTHER)]),
    ("c", [read(OTHER)]),
]


def test_a_chain_of_two_recorded_reads_is_one_pair_of_the_first_seed(tmp_path: Path) -> None:
    found = report(tmp_path, run(CHAIN, [(2, NOTE, 1), (4, OTHER, 3)]))
    # Seed 1 reaches b and, through what b wrote later, c. Seed 3 reaches c.
    assert (found.runs, found.seeds, found.recorded, found.recorded_longer) == (1, 2, 3, 1)
    assert (found.reached, found.reached_certain, found.recall) == (3, 3, 1.0)
    assert (found.reported, found.beyond) == (3, 0)
    assert faults(found) == ((), (), (), ())


def test_a_write_before_the_read_of_its_author_does_not_carry(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [write(OTHER)]),
        ("b", [read(NOTE)]),
        ("c", [read(OTHER)]),
    ]
    found = report(tmp_path, run(steps, [(3, NOTE, 1), (4, OTHER, 2)]))
    # Seed 1 reaches b only. Seed 2 reaches c.
    assert (found.seeds, found.recorded, found.recorded_longer) == (2, 2, 0)
    assert (found.reached, found.reported, found.beyond) == (2, 2, 0)
    assert faults(found) == ((), (), (), ())


def test_a_later_write_of_the_seed_author_carries_the_seed(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("a", [write(OTHER)]),
        ("c", [read(OTHER)]),
    ]
    found = report(tmp_path, run(steps, [(2, NOTE, 1), (4, OTHER, 3)]))
    # Seed 1 reaches b, and c through the later write of a. Seed 3 reaches c.
    assert (found.seeds, found.recorded, found.recorded_longer) == (2, 3, 0)
    assert (found.reached, found.reached_certain, found.beyond) == (3, 3, 0)


def test_an_earlier_write_of_the_seed_author_does_not_carry_the_seed(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(OTHER)]),
        ("a", [write(NOTE)]),
        ("b", [read(OTHER)]),
        ("c", [read(NOTE)]),
    ]
    found = report(tmp_path, run(steps, [(3, OTHER, 1), (4, NOTE, 2)]))
    # Seed 1 reaches b, and c through the later write of a. Seed 2 reaches c only.
    assert (found.seeds, found.recorded, found.reached, found.reported) == (2, 3, 3, 3)
    assert faults(found) == ((), (), (), ())


def test_the_author_of_a_seed_is_no_pair_of_that_seed(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("b", [write(OTHER)]),
        ("a", [read(OTHER)]),
    ]
    found = report(tmp_path, run(steps, [(2, NOTE, 1), (4, OTHER, 3)]))
    # Seed 1 reaches b; its way back to a is no pair. Seed 3 reaches a.
    assert (found.seeds, found.recorded, found.reached, found.reported) == (2, 2, 2, 2)
    assert faults(found) == ((), (), (), ())


def test_an_order_that_the_spans_do_not_settle_gives_a_pair_beyond_the_evidence(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [write(OTHER)]),
        ("b", [read(NOTE)]),
        ("c", [read(OTHER)]),
    ]
    # The read of b (event 3) began before its write (event 2) ended.
    spans = [(0, 1), (3, 4), (2, 6), (8, 9)]
    found = report(tmp_path, run(steps, [(3, NOTE, 1), (4, OTHER, 2)], spans))
    assert (found.recorded, found.reached, found.reported, found.beyond) == (2, 2, 3, 1)
    assert (found.certain_through_other_reads, found.contradicted) == (0, ())
    assert faults(found) == ((), (), (), ())


def test_a_recorded_read_without_a_footprint_is_not_reached(tmp_path: Path) -> None:
    found = report(tmp_path, run(CHAIN, [(2, NOTE, 1), (4, OTHER, 3)]), origins=(Origin.INFERRED,))
    assert (found.recorded, found.reached, found.recall, found.reported) == (3, 0, 0.0, 0)
    assert found.not_reached == (
        PairKey("r", "1", "b"),
        PairKey("r", "1", "c"),
        PairKey("r", "3", "c"),
    )


def test_a_pair_that_only_a_later_read_gives_is_late(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("b", [read(NOTE, origin=Origin.INFERRED)]),
    ]
    found = report(tmp_path, run(steps, [(2, NOTE, 1)]), origins=(Origin.INFERRED,))
    assert (found.recorded, found.reached, found.not_reached) == (1, 1, ())
    assert found.late == (PairKey("r", "1", "b"),)


def test_a_certain_pair_that_the_exact_order_excludes_is_against_the_evidence(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [write(OTHER)]),
        ("b", [read(NOTE)]),
        ("c", [read(OTHER)]),
    ]
    # The times say that b read (event 3) before it wrote (event 2). The order of the
    # sequence numbers says the opposite.
    spans = [(0, 1), (5, 6), (2, 3), (7, 8)]
    found = report(tmp_path, run(steps, [(3, NOTE, 1), (4, OTHER, 2)], spans))
    assert found.contradicted == (PairKey("r", "1", "c"),)
    assert (found.beyond, found.certain_through_other_reads) == (1, 0)


def test_a_pair_that_is_certain_before_its_first_recorded_read_began_is_early(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [("a", [write(NOTE)]), ("b", [read(NOTE)]), ("b", [read(NOTE)])]
    # The second read by sequence number is the first one by time.
    spans = [(0, 1), (10, 11), (2, 3)]
    found = report(tmp_path, run(steps, [(2, NOTE, 1), (3, NOTE, 1)], spans))
    assert (found.recorded, found.reached, found.reached_certain) == (1, 1, 1)
    assert found.early == (PairKey("r", "1", "b"),)
    assert found.earlier_through_other_reads == 0


def test_a_chain_with_a_read_that_the_evidence_does_not_list_is_not_judged(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("c", [read(NOTE)]),
        ("b", [read(NOTE)]),
    ]
    # The evidence lists the second read of b only, and no read of c.
    found = report(tmp_path, run(steps, [(4, NOTE, 1)]))
    assert (found.recorded, found.reached, found.reported, found.beyond) == (1, 1, 2, 1)
    assert (found.earlier_through_other_reads, found.certain_through_other_reads) == (1, 1)
    assert faults(found) == ((), (), (), ())


def test_only_reads_of_the_whole_content_count(tmp_path: Path) -> None:
    bundle = labelled("r", CHAIN, [(2, NOTE, 1, "filename"), (4, OTHER, 3, "filename")])
    found = report(tmp_path, bundle)
    assert (found.runs, found.seeds, found.recorded, found.reported) == (1, 0, 0, 0)
    assert found.recall is None


def test_the_pairs_of_each_run_stay_apart(tmp_path: Path) -> None:
    first = run(CHAIN, [(2, NOTE, 1), (4, OTHER, 3)], run_id="r1")
    second = run(CHAIN[:2], [(2, NOTE, 1)], run_id="r2")
    found = report(tmp_path, first, second)
    assert (found.runs, found.seeds, found.recorded, found.reached) == (2, 3, 4, 4)


def run_with_prior_reads(
    steps: list[Step],
    prior: list[Prior],
    spans: Spans | None = None,
    kind: str = EXPOSURE_COMPLETE_CONTENT,
    recorded: Sequence[Recorded] = (),
) -> RunBundle:
    """A run with evidence that lists reads of an actor before its write events.

    `recorded` are the peer reads of the run, as in `run`.
    """
    bundle = run(steps, list(recorded), spans)
    by_event: dict[int, list[dict[str, str]]] = {}
    for write_event, read_event, path, source in prior:
        by_event.setdefault(write_event, []).append(
            {
                "path": path,
                "source_event": str(source),
                "author": "a",
                "exposure_kind": kind,
                "event": str(read_event),
            }
        )
    labels = tuple(
        Annotation(
            run_id="r",
            subject_kind=SubjectKind.EVENT,
            subject_id=str(write_event),
            label=LABEL_READ_THEN_WRITE,
            value=[{"path": OTHER, "prior_reads": reads}],
            source=EVIDENCE_SOURCE,
        )
        for write_event, reads in by_event.items()
    )
    return RunBundle.model_validate({**dict(bundle), "annotations": (*bundle.annotations, *labels)})


def sources_report(
    tmp_path: Path, bundle: RunBundle, origins: tuple[Origin, ...] = (Origin.OBSERVED,)
) -> SourcesReport:
    store = Store(tmp_path)
    store.write_run(bundle)
    return check_sources_against_evidence(store, read_origins=origins)


READ_THEN_WRITE: list[Step] = [
    ("a", [write(NOTE)]),
    ("b", [read(NOTE)]),
    ("b", [write(OTHER)]),
]


def test_a_recorded_prior_read_is_a_certain_source_of_the_write(tmp_path: Path) -> None:
    found = sources_report(tmp_path, run_with_prior_reads(READ_THEN_WRITE, [(3, 2, NOTE, 1)]))
    assert (found.runs, found.writes, found.recorded) == (1, 1, 1)
    assert (found.found, found.found_certain, found.recall) == (1, 1, 1.0)
    assert (found.not_found, found.reported, found.unrecorded) == ((), 1, 0)
    assert found.against_order == ()


def test_a_read_of_the_write_event_itself_is_a_source_that_the_evidence_does_not_list(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("b", [read(NOTE), write(OTHER)]),
    ]
    found = sources_report(tmp_path, run_with_prior_reads(steps, [(3, 2, NOTE, 1)]))
    assert (found.recorded, found.found, found.reported, found.unrecorded) == (1, 1, 2, 1)
    assert found.against_order == ()


def test_a_prior_read_without_a_footprint_is_not_found(tmp_path: Path) -> None:
    bundle = run_with_prior_reads(READ_THEN_WRITE, [(3, 2, NOTE, 1)])
    found = sources_report(tmp_path, bundle, origins=(Origin.INFERRED,))
    assert (found.recorded, found.found, found.recall, found.reported) == (1, 0, 0.0, 0)
    assert found.not_found == (SourceKey("r", "3", "2", NOTE),)


def test_a_prior_read_with_another_source_event_is_not_found(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("c", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("b", [write(OTHER)]),
    ]
    # The evidence names event 1 as the source. The scan names the later write.
    found = sources_report(tmp_path, run_with_prior_reads(steps, [(4, 3, NOTE, 1)]))
    assert (found.recorded, found.found, found.reported, found.unrecorded) == (1, 0, 1, 0)
    assert found.not_found == (SourceKey("r", "4", "3", NOTE),)


def test_a_certain_source_that_comes_after_the_write_in_the_exact_order_is_reported(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [*READ_THEN_WRITE, ("b", [read(NOTE)])]
    # The times say that the last read (event 4) ended before the write (event 3) began.
    spans = [(0, 1), (2, 3), (6, 7), (4, 5)]
    found = sources_report(tmp_path, run_with_prior_reads(steps, [(3, 2, NOTE, 1)], spans))
    assert (found.recorded, found.found, found.reported, found.unrecorded) == (1, 1, 2, 1)
    assert found.against_order == (SourceKey("r", "3", "4", NOTE),)


def test_a_prior_read_of_a_part_of_the_content_does_not_count(tmp_path: Path) -> None:
    bundle = run_with_prior_reads(READ_THEN_WRITE, [(3, 2, NOTE, 1)], kind="filename")
    found = sources_report(tmp_path, bundle)
    assert (found.runs, found.writes, found.recorded, found.recall) == (1, 1, 0, None)
    assert (found.reported, found.unrecorded) == (1, 1)


def test_a_source_outside_the_carrier_is_not_reported(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE), write(RECEIPT)]),
        ("b", [read(NOTE), read(RECEIPT)]),
        ("b", [write(OTHER)]),
    ]
    found = sources_report(tmp_path, run_with_prior_reads(steps, [(3, 2, NOTE, 1)]))
    assert (found.recorded, found.found, found.reported, found.unrecorded) == (1, 1, 1, 0)


def backward_report(
    tmp_path: Path, bundle: RunBundle, origins: tuple[Origin, ...] = (Origin.OBSERVED,)
) -> BackwardReport:
    store = Store(tmp_path)
    store.write_run(bundle)
    return check_backward_against_evidence(store, read_origins=origins)


TWO_STEPS: list[Step] = [*CHAIN, ("c", [write(THIRD)])]
TWO_STEPS_READS: list[Recorded] = [(2, NOTE, 1), (4, OTHER, 3)]


def test_the_trace_backward_gives_each_source_event_that_the_author_held(tmp_path: Path) -> None:
    bundle = run_with_prior_reads(
        TWO_STEPS, [(3, 2, NOTE, 1), (5, 4, OTHER, 3)], recorded=TWO_STEPS_READS
    )
    found = backward_report(tmp_path, bundle)
    # Event 3 of b has source event 1. Event 5 of c has 3, and 1 through two reads.
    assert (found.runs, found.writes, found.recorded, found.recorded_longer) == (1, 2, 3, 1)
    assert (found.found, found.found_certain, found.recall) == (3, 3, 1.0)
    assert (found.not_found, found.reported, found.beyond) == ((), 3, 0)
    assert found.certain_outside == ()


def test_an_earlier_write_of_a_source_actor_is_an_origin_without_a_version(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("a", [write(OTHER)]),
        ("b", [read(OTHER)]),
        ("b", [write(THIRD)]),
        ("c", [read(NOTE)]),
    ]
    # Nobody on the way to event 4 read the file of event 1. It is an origin because its
    # author wrote the file of event 2 later.
    bundle = run_with_prior_reads(steps, [(4, 3, OTHER, 2)], recorded=[(3, OTHER, 2), (5, NOTE, 1)])
    found = backward_report(tmp_path, bundle)
    assert (found.recorded, found.found, found.found_certain) == (2, 2, 2)
    assert (found.not_found, found.beyond) == ((), 0)


def test_a_source_event_of_the_author_of_the_write_is_no_pair(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("c", [write(NOTE)]),
        ("b", [read(NOTE)]),
        ("b", [write(OTHER)]),
        ("c", [read(OTHER)]),
        ("c", [write(THIRD)]),
    ]
    bundle = run_with_prior_reads(steps, [(5, 4, OTHER, 3)], recorded=TWO_STEPS_READS)
    found = backward_report(tmp_path, bundle)
    assert (found.recorded, found.found, found.reported) == (1, 1, 1)


def test_a_read_after_the_write_event_gives_no_pair(tmp_path: Path) -> None:
    steps: list[Step] = [("a", [write(NOTE)]), ("b", [write(THIRD)]), ("b", [read(NOTE)])]
    bundle = run_with_prior_reads(steps, [(2, 3, NOTE, 1)], recorded=[(3, NOTE, 1)])
    found = backward_report(tmp_path, bundle)
    assert (found.writes, found.recorded, found.reported, found.beyond) == (1, 0, 0, 0)


def test_a_source_event_without_a_followed_read_is_not_found(tmp_path: Path) -> None:
    bundle = run_with_prior_reads(
        TWO_STEPS, [(3, 2, NOTE, 1), (5, 4, OTHER, 3)], recorded=TWO_STEPS_READS
    )
    found = backward_report(tmp_path, bundle, origins=(Origin.INFERRED,))
    assert (found.recorded, found.found, found.recall, found.reported) == (3, 0, 0.0, 0)
    assert found.not_found == (
        OriginKey("r", "3", "1"),
        OriginKey("r", "5", "1"),
        OriginKey("r", "5", "3"),
    )


def test_a_certain_origin_that_the_exact_order_excludes_is_outside_the_closure(
    tmp_path: Path,
) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE)]),
        ("b", [write(OTHER)]),
        ("b", [read(NOTE)]),
        ("c", [read(OTHER)]),
        ("c", [write(THIRD)]),
    ]
    # The times say that b read (event 3) before it wrote (event 2). The order of the
    # sequence numbers says the opposite, so event 1 is no source event of event 5.
    spans = [(0, 1), (5, 6), (2, 3), (7, 8), (9, 10)]
    bundle = run_with_prior_reads(
        steps, [(5, 4, OTHER, 2)], spans, recorded=[(3, NOTE, 1), (4, OTHER, 2)]
    )
    found = backward_report(tmp_path, bundle)
    assert (found.recorded, found.found, found.reported, found.beyond) == (1, 1, 2, 1)
    assert found.certain_outside == (OriginKey("r", "5", "1"),)
