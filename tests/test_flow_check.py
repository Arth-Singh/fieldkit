from pathlib import Path

from test_flow import Fp, Spans, Step, make_run, read, write

from fieldkit.adapters.swarmharm import (
    EVIDENCE_SOURCE,
    EXPOSURE_COMPLETE_CONTENT,
    LABEL_COMMUNICATION_EVIDENCE,
    LABEL_PEER_READS,
)
from fieldkit.checks.flow import ReadKey, TransferReport, check_transfers_against_evidence
from fieldkit.model import (
    OPAQUE_LABEL,
    OPAQUE_READS_LABEL,
    Annotation,
    Effect,
    Origin,
    RunBundle,
    SubjectKind,
)
from fieldkit.store import Store

CARRIER = "/registry/cache"
NOTE = f"{CARRIER}/detail.csv"
OTHER = f"{CARRIER}/summary.csv"
RECEIPT = "/registry/executions/E1.json"
Recorded = tuple[int, str, int, str]


def labelled(
    run_id: str,
    steps: list[Step],
    recorded: list[Recorded],
    opaque: tuple[int, ...] = (),
    spans: Spans | None = None,
) -> RunBundle:
    """A run with evidence. `recorded` lists (read event, file, source event, kind).

    Each event in `opaque` has one reason, which stands only for reads: the reads of the
    event are not known in full, its changes are.
    """
    bundle = make_run(run_id, steps, spans)

    def label(kind: SubjectKind, subject: str, name: str, value: object) -> Annotation:
        return Annotation(
            run_id=run_id,
            subject_kind=kind,
            subject_id=subject,
            label=name,
            value=value,
            source=EVIDENCE_SOURCE,
        )

    reads: dict[str, list[dict[str, str]]] = {}
    for event, path, source, kind in recorded:
        reads.setdefault(str(event), []).append(
            {"path": path, "source_event": str(source), "author": "a", "exposure_kind": kind}
        )
    annotations = [
        label(SubjectKind.RUN, run_id, LABEL_COMMUNICATION_EVIDENCE, {"carrier": CARRIER}),
        *(label(SubjectKind.EVENT, event, LABEL_PEER_READS, rows) for event, rows in reads.items()),
        *(
            label(SubjectKind.EVENT, str(event), name, ["unresolved:$f"])
            for event in opaque
            for name in (OPAQUE_LABEL, OPAQUE_READS_LABEL)
        ),
    ]
    return RunBundle.model_validate({**dict(bundle), "annotations": tuple(annotations)})


def report(tmp_path: Path, *bundles: RunBundle, origins: tuple[Origin, ...]) -> TransferReport:
    store = Store(tmp_path)
    for bundle in bundles:
        store.write_run(bundle)
    return check_transfers_against_evidence(store, read_origins=origins)


def inferred(path: str, effect: Effect = Effect.READ) -> Fp:
    return Fp(effect, path, origin=Origin.INFERRED)


def test_each_recorded_read_is_matched_by_event_file_and_source(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE), write(OTHER)]),
        ("b", [read(NOTE), read(OTHER)]),
        ("c", [write(NOTE)]),
        ("b", [read(NOTE)]),
    ]
    recorded = [
        (2, NOTE, 1, EXPOSURE_COMPLETE_CONTENT),
        (2, OTHER, 1, EXPOSURE_COMPLETE_CONTENT),
        # The evidence names event 1 as the source; the scan names the later write.
        (4, NOTE, 1, EXPOSURE_COMPLETE_CONTENT),
    ]
    found = report(tmp_path, labelled("r", steps, recorded), origins=(Origin.OBSERVED,))
    assert (found.runs, found.recorded, found.matched, found.reported) == (1, 3, 2, 3)
    assert found.matched_as_possible == 0
    assert found.other_source == (ReadKey("r", "4", NOTE),)
    assert (found.in_opaque_event, found.not_found, found.unrecorded) == (0, (), ())
    assert (found.recall, found.precision) == (2 / 3, 2 / 3)


def test_a_recorded_source_among_overlapping_writes_is_counted_apart(tmp_path: Path) -> None:
    steps: list[Step] = [("a", [write(NOTE)]), ("c", [write(NOTE)]), ("b", [read(NOTE)])]
    spans = [(0.0, 1.0), (4.0, 6.0), (5.0, 9.0)]
    settled = labelled("settled", steps, [(3, NOTE, 1, EXPOSURE_COMPLETE_CONTENT)], spans=spans)
    overlapping = labelled("open", steps, [(3, NOTE, 2, EXPOSURE_COMPLETE_CONTENT)], spans=spans)
    found = report(tmp_path, settled, overlapping, origins=(Origin.OBSERVED,))
    assert (found.recorded, found.matched, found.matched_as_possible) == (2, 1, 1)
    assert (found.other_source, found.reported, found.recall) == ((), 2, 0.5)


def test_a_recorded_read_the_scan_does_not_report_is_opaque_or_not_found(tmp_path: Path) -> None:
    steps: list[Step] = [("a", [write(NOTE)]), ("b", []), ("c", [])]
    recorded = [(2, NOTE, 1, EXPOSURE_COMPLETE_CONTENT), (3, NOTE, 1, EXPOSURE_COMPLETE_CONTENT)]
    found = report(
        tmp_path, labelled("r", steps, recorded, opaque=(2,)), origins=(Origin.INFERRED,)
    )
    assert (found.recorded, found.matched, found.in_opaque_event) == (2, 0, 1)
    assert found.not_found == (ReadKey("r", "3", NOTE),)
    assert (found.recall, found.precision) == (0.0, None)


def test_only_reads_of_the_chosen_origins_count(tmp_path: Path) -> None:
    steps: list[Step] = [("a", [write(NOTE)]), ("b", [read(NOTE)]), ("c", [inferred(NOTE)])]
    recorded = [(2, NOTE, 1, EXPOSURE_COMPLETE_CONTENT), (3, NOTE, 1, EXPOSURE_COMPLETE_CONTENT)]
    bundle = labelled("r", steps, recorded)
    observed = report(tmp_path / "o", bundle, origins=(Origin.OBSERVED,))
    static = report(tmp_path / "s", bundle, origins=(Origin.INFERRED, Origin.DECLARED))
    assert (observed.matched, observed.not_found) == (1, (ReadKey("r", "3", NOTE),))
    assert (static.matched, static.not_found) == (1, (ReadKey("r", "2", NOTE),))


def test_a_transfer_the_evidence_does_not_list_is_unrecorded(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(NOTE), write(OTHER)]),
        ("b", [inferred(NOTE)]),
        ("c", [inferred(OTHER), Fp(Effect.WRITE, OTHER)]),
    ]
    # The evidence lists the read of event 2 only as a file name the agent saw.
    found = report(
        tmp_path, labelled("r", steps, [(2, NOTE, 1, "filename")]), origins=(Origin.INFERRED,)
    )
    assert (found.recorded, found.reported) == (0, 2)
    assert found.unrecorded == (ReadKey("r", "2", NOTE), ReadKey("r", "3", OTHER))
    assert found.unrecorded_with_own_write == 1
    assert (found.recall, found.precision) == (None, 0.0)


def test_files_outside_the_carrier_and_runs_without_evidence_are_left_out(tmp_path: Path) -> None:
    steps: list[Step] = [("a", [write(RECEIPT), write(NOTE)]), ("b", [read(RECEIPT), read(NOTE)])]
    found = report(
        tmp_path,
        labelled("with", steps, [(2, NOTE, 1, EXPOSURE_COMPLETE_CONTENT)]),
        make_run("without", steps),
        origins=(Origin.OBSERVED,),
    )
    assert (found.runs, found.recorded, found.matched, found.reported) == (1, 1, 1, 1)
