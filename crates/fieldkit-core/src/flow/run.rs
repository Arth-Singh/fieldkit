//! The transfers of one run, from the footprints the scan selected and the time spans of
//! the events they belong to.
//!
//! The result must not depend on the order in which the rows arrive: files and row groups
//! are read in parallel. Every choice between two candidates is therefore made by a total
//! order, [`RunRows::lateness`] and [`RunRows::preference`].

use std::cmp::Ordering;
use std::collections::HashMap;
use std::sync::Arc;

use super::{Origin, ReadEffect, Transfer};
use crate::pattern::PathPattern;

/// The start and the end of an event, in seconds since the epoch.
pub(crate) type Span = (f64, f64);

/// The names of one kind in a run, each with a small number that stands for it.
#[derive(Default)]
struct Names {
    ids: HashMap<Arc<str>, u32>,
    names: Vec<Arc<str>>,
}

impl Names {
    /// The number of a name. `None` when the run has more names than a `u32` can count.
    fn id(&mut self, name: &str) -> Option<u32> {
        if let Some(id) = self.ids.get(name) {
            return Some(*id);
        }
        let id = u32::try_from(self.names.len()).ok()?;
        let name: Arc<str> = Arc::from(name);
        self.ids.insert(Arc::clone(&name), id);
        self.names.push(name);
        Some(id)
    }

    fn name(&self, id: u32) -> &Arc<str> {
        &self.names[id as usize]
    }
}

/// What a selected footprint does to its file.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Action {
    Read {
        effect: ReadEffect,
        origin: Origin,
        is_pattern: bool,
    },
    Write,
    Delete,
}

/// One selected footprint on a file, as the reader hands it over.
pub(crate) struct Footprint<'a> {
    pub seq: i64,
    pub event_id: &'a str,
    pub actor_id: &'a str,
    pub resource: &'a str,
    /// The byte of `resource` at which the path starts, after `file://` and the namespace.
    pub path_start: usize,
    pub action: Action,
}

struct FootprintRow {
    seq: i64,
    event: u32,
    actor: u32,
    resource: u32,
    action: Action,
}

/// The time spans of events, in the order the events table lists them.
#[derive(Default)]
struct EventTimes {
    ids: String,
    id_ends: Vec<usize>,
    spans: Vec<Option<Span>>,
}

impl EventTimes {
    fn push(&mut self, event_id: &str, span: Option<Span>) {
        self.ids.push_str(event_id);
        self.id_ends.push(self.ids.len());
        self.spans.push(span);
    }

    fn iter(&self) -> impl Iterator<Item = (&str, Option<Span>)> {
        let starts = std::iter::once(0).chain(self.id_ends.iter().copied());
        starts
            .zip(&self.id_ends)
            .zip(&self.spans)
            .map(|((start, end), span)| (&self.ids[start..*end], *span))
    }
}

/// The rows of one run that the scan needs, collected from any number of files.
#[derive(Default)]
pub(crate) struct RunRows {
    events: Names,
    actors: Names,
    resources: Names,
    /// For each resource, the byte at which its path starts.
    path_starts: Vec<usize>,
    footprints: Vec<FootprintRow>,
    /// The events of the writes to a pattern. The scan counts them and does not follow them.
    pattern_write_events: Vec<u32>,
    times: EventTimes,
}

/// What the scan found in one run.
pub(crate) struct RunTransfers {
    pub transfers: Vec<Transfer>,
    pub unfollowed_pattern_writes: u64,
}

/// An event as one of its footprints records it, with its span on the clock of the run.
#[derive(Clone, Copy)]
struct Occurrence {
    event: u32,
    actor: u32,
    seq: i64,
    start: f64,
    end: f64,
}

struct Change {
    at: Occurrence,
    is_delete: bool,
}

struct Read {
    at: Occurrence,
    resource: u32,
    effect: ReadEffect,
    origin: Origin,
    is_pattern: bool,
}

/// One way in which a read event got the version of a file that a write event made.
#[derive(Clone, Copy)]
struct Candidate {
    read: Occurrence,
    write: Occurrence,
    resource: u32,
    effect: ReadEffect,
    origin: Origin,
    through_pattern: bool,
    own_write_in_event: bool,
    concurrent: bool,
}

const TOO_MANY_NAMES: &str = "the run has more than 2^32 different names";

impl RunRows {
    pub fn add_footprint(&mut self, footprint: Footprint<'_>) -> Result<(), String> {
        let resources_before = self.resources.names.len();
        let row = FootprintRow {
            seq: footprint.seq,
            event: self.events.id(footprint.event_id).ok_or(TOO_MANY_NAMES)?,
            actor: self.actors.id(footprint.actor_id).ok_or(TOO_MANY_NAMES)?,
            resource: self
                .resources
                .id(footprint.resource)
                .ok_or(TOO_MANY_NAMES)?,
            action: footprint.action,
        };
        if self.resources.names.len() > resources_before {
            self.path_starts.push(footprint.path_start);
        }
        self.footprints.push(row);
        Ok(())
    }

    pub fn add_pattern_write(&mut self, event_id: &str) -> Result<(), String> {
        let event = self.events.id(event_id).ok_or(TOO_MANY_NAMES)?;
        self.pattern_write_events.push(event);
        Ok(())
    }

    /// Record the time span of an event. `None` is an event without a time.
    pub fn add_event(&mut self, event_id: &str, span: Option<Span>) {
        self.times.push(event_id, span);
    }

    /// Follow the files of the run and return its transfers, in the order
    /// `(read_seq, resource, write_seq)`.
    pub fn transfers(&self, run_id: &Arc<str>) -> Result<RunTransfers, String> {
        let spans = self.spans_of_used_events()?;
        // A run in which a used event has no time uses the sequence numbers as its clock.
        let timed = spans.iter().all(Option::is_some);
        let occurrence = |row: &FootprintRow| {
            let (start, end) = match spans[row.event as usize] {
                Some(span) if timed => span,
                _ => (row.seq as f64, row.seq as f64),
            };
            Occurrence {
                event: row.event,
                actor: row.actor,
                seq: row.seq,
                start,
                end,
            }
        };

        // Every change of a file in the run, by resource.
        let mut histories: Vec<Vec<Change>> = Vec::new();
        histories.resize_with(self.resources.names.len(), Vec::new);
        let mut reads = Vec::new();
        for row in &self.footprints {
            let at = occurrence(row);
            match row.action {
                Action::Read {
                    effect,
                    origin,
                    is_pattern,
                } => reads.push(Read {
                    at,
                    resource: row.resource,
                    effect,
                    origin,
                    is_pattern,
                }),
                Action::Write | Action::Delete => histories[row.resource as usize].push(Change {
                    at,
                    is_delete: row.action == Action::Delete,
                }),
            }
        }

        let mut found: HashMap<(u32, u32, u32), Candidate> = HashMap::new();
        let mut pattern_matches = PatternMatches::new(self, &histories);
        let mut sources = Vec::new();
        for read in &reads {
            let exact = [read.resource];
            let files: &[u32] = if read.is_pattern {
                pattern_matches.files(read.resource)
            } else {
                &exact
            };
            for file in files {
                let history = &histories[*file as usize];
                let own_write_in_event = history
                    .iter()
                    .any(|change| change.at.event == read.at.event);
                self.sources(&read.at, history, &mut sources);
                for (change, concurrent) in &sources {
                    let write = history[*change].at;
                    if write.actor == read.at.actor {
                        continue;
                    }
                    let candidate = Candidate {
                        read: read.at,
                        write,
                        resource: *file,
                        effect: read.effect,
                        origin: read.origin,
                        through_pattern: read.is_pattern,
                        own_write_in_event,
                        concurrent: *concurrent,
                    };
                    found
                        .entry((read.at.event, *file, write.event))
                        .and_modify(|kept| {
                            if self.preference(&candidate, kept) == Ordering::Less {
                                *kept = candidate;
                            }
                        })
                        .or_insert(candidate);
                }
            }
        }

        let mut kept: Vec<Candidate> = found.into_values().collect();
        kept.sort_by(|a, b| self.report_order(a, b));
        let transfers = kept
            .iter()
            .map(|candidate| Transfer {
                run_id: Arc::clone(run_id),
                resource: Arc::clone(self.resources.name(candidate.resource)),
                writer: Arc::clone(self.actors.name(candidate.write.actor)),
                write_event: Arc::clone(self.events.name(candidate.write.event)),
                write_seq: candidate.write.seq,
                reader: Arc::clone(self.actors.name(candidate.read.actor)),
                read_event: Arc::clone(self.events.name(candidate.read.event)),
                read_seq: candidate.read.seq,
                read_effect: candidate.effect,
                read_origin: candidate.origin,
                through_pattern: candidate.through_pattern,
                own_write_in_event: candidate.own_write_in_event,
                concurrent: candidate.concurrent,
            })
            .collect();
        Ok(RunTransfers {
            transfers,
            unfollowed_pattern_writes: self.pattern_write_events.len() as u64,
        })
    }

    /// The time span of every event that a selected footprint names, by event number.
    ///
    /// A footprint must name exactly one event of the run: the store checks that when it
    /// writes a run. An event the scan does not use is not looked at.
    fn spans_of_used_events(&self) -> Result<Vec<Option<Span>>, String> {
        let mut spans: Vec<Option<Option<Span>>> = vec![None; self.events.names.len()];
        for (event_id, span) in self.times.iter() {
            let Some(event) = self.events.ids.get(event_id) else {
                continue;
            };
            if spans[*event as usize].replace(span).is_some() {
                return Err(format!(
                    "the table 'events' holds event '{event_id}' more than once"
                ));
            }
        }
        spans
            .into_iter()
            .zip(&self.events.names)
            .map(|(span, event_id)| {
                span.ok_or_else(|| {
                    format!(
                        "a footprint names event '{event_id}', which the table 'events' does not hold"
                    )
                })
            })
            .collect()
    }

    fn path(&self, resource: u32) -> &str {
        &self.resources.name(resource)[self.path_starts[resource as usize]..]
    }

    fn namespace(&self, resource: u32) -> &str {
        &self.resources.name(resource)[..self.path_starts[resource as usize]]
    }

    /// Collect the writes a read may have seen, each with whether its order is unsettled.
    ///
    /// The settled source is the last change that ended before the read began. Any other
    /// write may be the version read as well, unless the order rules it out: it began after
    /// the read ended, or it ended before the settled source began. A write that begins at
    /// the instant the read ends is not after the read. The changes of the reading event
    /// itself are left out.
    fn sources(&self, read: &Occurrence, history: &[Change], sources: &mut Vec<(usize, bool)>) {
        sources.clear();
        let settled = history
            .iter()
            .enumerate()
            .filter(|(_, change)| change.at.event != read.event && change.at.end < read.start)
            .max_by(|(_, a), (_, b)| self.lateness(a, b))
            .map(|(index, _)| index);
        if let Some(index) = settled
            && !history[index].is_delete
        {
            sources.push((index, false));
        }
        for (index, change) in history.iter().enumerate() {
            if change.at.event == read.event
                || Some(index) == settled
                || change.is_delete
                || change.at.start > read.end
            {
                continue;
            }
            if let Some(settled) = settled
                && change.at.end < history[settled].at.start
            {
                continue;
            }
            sources.push((index, true));
        }
    }

    /// Order the changes of one file by when they ended.
    ///
    /// An event that both writes and deletes a file leaves the file in place: its write is
    /// the later change. The event id and the actor only decide between rows that a valid
    /// store does not hold: two events with one sequence number, or one event with two
    /// actors.
    fn lateness(&self, a: &Change, b: &Change) -> Ordering {
        compare_times(a.at.end, b.at.end)
            .then(a.at.seq.cmp(&b.at.seq))
            .then(b.is_delete.cmp(&a.is_delete))
            .then_with(|| {
                self.events
                    .name(a.at.event)
                    .cmp(self.events.name(b.at.event))
            })
            .then_with(|| {
                self.actors
                    .name(a.at.actor)
                    .cmp(self.actors.name(b.at.actor))
            })
    }

    /// Order the candidates that one read event gives for one file and one write event.
    ///
    /// The strongest origin comes first, then an exact path before a pattern, a read before
    /// an execute, and a settled source before a possible one. The last four fields only
    /// differ when the footprints of one event disagree on its actor or sequence number.
    fn preference(&self, a: &Candidate, b: &Candidate) -> Ordering {
        origin_rank(a.origin)
            .cmp(&origin_rank(b.origin))
            .then(a.through_pattern.cmp(&b.through_pattern))
            .then(effect_rank(a.effect).cmp(&effect_rank(b.effect)))
            .then(a.concurrent.cmp(&b.concurrent))
            .then_with(|| {
                self.actors
                    .name(a.write.actor)
                    .cmp(self.actors.name(b.write.actor))
            })
            .then(a.write.seq.cmp(&b.write.seq))
            .then_with(|| {
                self.actors
                    .name(a.read.actor)
                    .cmp(self.actors.name(b.read.actor))
            })
            .then(a.read.seq.cmp(&b.read.seq))
    }

    /// The order of the transfers of a run in the result.
    fn report_order(&self, a: &Candidate, b: &Candidate) -> Ordering {
        a.read
            .seq
            .cmp(&b.read.seq)
            .then_with(|| {
                self.resources
                    .name(a.resource)
                    .cmp(self.resources.name(b.resource))
            })
            .then(a.write.seq.cmp(&b.write.seq))
            .then_with(|| {
                self.events
                    .name(a.read.event)
                    .cmp(self.events.name(b.read.event))
            })
            .then_with(|| {
                self.events
                    .name(a.write.event)
                    .cmp(self.events.name(b.write.event))
            })
    }
}

/// Compare two times. The reader refuses a time that is not a number, so the order is total.
fn compare_times(a: f64, b: f64) -> Ordering {
    a.partial_cmp(&b).unwrap_or(Ordering::Equal)
}

/// When several footprints of one event read the same file, the transfer names the origin
/// that gives the strongest evidence.
fn origin_rank(origin: Origin) -> u8 {
    match origin {
        Origin::Observed => 0,
        Origin::Declared => 1,
        Origin::Inferred => 2,
    }
}

fn effect_rank(effect: ReadEffect) -> u8 {
    match effect {
        ReadEffect::Read => 0,
        ReadEffect::Execute => 1,
    }
}

/// The files that each pattern of a run matches.
///
/// A read of a pattern reads every file of its namespace that the run changes and whose
/// path matches. The set does not depend on the time of the read, so it is found once for
/// each pattern.
struct PatternMatches<'a> {
    rows: &'a RunRows,
    histories: &'a [Vec<Change>],
    /// The changed files of each namespace. Built for the first pattern.
    changed_files: Option<HashMap<&'a str, Vec<u32>>>,
    files_of_pattern: HashMap<u32, Vec<u32>>,
}

impl<'a> PatternMatches<'a> {
    fn new(rows: &'a RunRows, histories: &'a [Vec<Change>]) -> Self {
        Self {
            rows,
            histories,
            changed_files: None,
            files_of_pattern: HashMap::new(),
        }
    }

    fn files(&mut self, pattern: u32) -> &[u32] {
        let rows = self.rows;
        let histories = self.histories;
        let changed_files = self.changed_files.get_or_insert_with(|| {
            let mut changed: HashMap<&str, Vec<u32>> = HashMap::new();
            for (resource, history) in (0u32..).zip(histories) {
                if !history.is_empty() {
                    changed
                        .entry(rows.namespace(resource))
                        .or_default()
                        .push(resource);
                }
            }
            changed
        });
        self.files_of_pattern.entry(pattern).or_insert_with(|| {
            let matcher = PathPattern::new(rows.path(pattern));
            changed_files
                .get(rows.namespace(pattern))
                .map(|files| {
                    files
                        .iter()
                        .copied()
                        .filter(|file| matcher.matches(rows.path(*file)))
                        .collect()
                })
                .unwrap_or_default()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const FILE: &str = "file://shared/n/x";

    fn read_action(origin: Origin) -> Action {
        Action::Read {
            effect: ReadEffect::Read,
            origin,
            is_pattern: false,
        }
    }

    /// A run in which event `n` has sequence number `n`. Each step is
    /// `(event, actor, resource, action)`.
    fn run(steps: &[(i64, &str, &str, Action)], spans: &[(i64, Option<Span>)]) -> RunRows {
        let mut rows = RunRows::default();
        for (event, span) in spans {
            rows.add_event(&event.to_string(), *span);
        }
        for (event, actor, resource, action) in steps {
            rows.add_footprint(Footprint {
                seq: *event,
                event_id: &event.to_string(),
                actor_id: actor,
                resource,
                path_start: "file://shared".len(),
                action: *action,
            })
            .expect("a small run has few names");
        }
        rows
    }

    fn untimed(events: i64) -> Vec<(i64, Option<Span>)> {
        (1..=events).map(|event| (event, None)).collect()
    }

    /// Each transfer as (write event, read event, order unsettled).
    fn sources(rows: &RunRows) -> Vec<(String, String, bool)> {
        let run_id: Arc<str> = Arc::from("r");
        rows.transfers(&run_id)
            .expect("the run is consistent")
            .transfers
            .iter()
            .map(|t| {
                (
                    t.write_event.to_string(),
                    t.read_event.to_string(),
                    t.concurrent,
                )
            })
            .collect()
    }

    fn source(write: &str, read: &str, concurrent: bool) -> (String, String, bool) {
        (write.to_string(), read.to_string(), concurrent)
    }

    #[test]
    fn the_last_writer_before_the_read_is_the_source() {
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "c", FILE, Action::Write),
                (3, "b", FILE, read_action(Origin::Observed)),
                (4, "c", FILE, read_action(Origin::Observed)),
            ],
            &untimed(4),
        );
        assert_eq!(sources(&rows), [source("2", "3", false)]);
    }

    #[test]
    fn a_deleted_file_carries_nothing() {
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "a", FILE, Action::Delete),
                (3, "b", FILE, read_action(Origin::Observed)),
            ],
            &untimed(3),
        );
        assert_eq!(sources(&rows), []);
    }

    #[test]
    fn a_write_that_overlaps_the_read_is_a_possible_source() {
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "c", FILE, Action::Write),
                (3, "b", FILE, read_action(Origin::Observed)),
            ],
            &[
                (1, Some((0.0, 1.0))),
                (2, Some((4.0, 6.0))),
                (3, Some((5.0, 9.0))),
            ],
        );
        assert_eq!(
            sources(&rows),
            [source("1", "3", false), source("2", "3", true)]
        );
    }

    #[test]
    fn a_write_that_ended_when_the_read_began_is_not_settled() {
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "b", FILE, read_action(Origin::Observed)),
            ],
            &[(1, Some((0.0, 5.0))), (2, Some((5.0, 9.0)))],
        );
        assert_eq!(sources(&rows), [source("1", "2", true)]);
    }

    #[test]
    fn a_write_that_began_when_the_read_ended_is_a_possible_source() {
        let steps = [
            (1, "b", FILE, read_action(Origin::Observed)),
            (2, "a", FILE, Action::Write),
        ];
        let touching = run(&steps, &[(1, Some((2.0, 5.0))), (2, Some((5.0, 9.0)))]);
        assert_eq!(sources(&touching), [source("2", "1", true)]);
        let later = run(&steps, &[(1, Some((2.0, 5.0))), (2, Some((5.5, 9.0)))]);
        assert_eq!(sources(&later), []);
    }

    #[test]
    fn two_events_at_one_instant_are_possible_sources_of_each_other() {
        const OTHER: &str = "file://shared/n/y";
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (1, "a", OTHER, read_action(Origin::Observed)),
                (2, "b", OTHER, Action::Write),
                (2, "b", FILE, read_action(Origin::Observed)),
            ],
            &[(1, Some((5.0, 5.0))), (2, Some((5.0, 5.0)))],
        );
        assert_eq!(
            sources(&rows),
            [source("2", "1", true), source("1", "2", true)]
        );
    }

    #[test]
    fn one_event_without_time_puts_the_run_on_the_sequence_clock() {
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "c", FILE, Action::Write),
                (3, "b", FILE, read_action(Origin::Observed)),
            ],
            &[(1, None), (2, Some((4.0, 6.0))), (3, Some((5.0, 9.0)))],
        );
        assert_eq!(sources(&rows), [source("2", "3", false)]);
    }

    #[test]
    fn an_event_without_time_that_no_selected_footprint_names_does_not_count() {
        let rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "c", FILE, Action::Write),
                (3, "b", FILE, read_action(Origin::Observed)),
            ],
            &[
                (1, Some((0.0, 1.0))),
                (2, Some((4.0, 6.0))),
                (3, Some((5.0, 9.0))),
                (4, None),
            ],
        );
        assert_eq!(
            sources(&rows),
            [source("1", "3", false), source("2", "3", true)]
        );
    }

    #[test]
    fn a_write_to_a_pattern_in_an_event_without_time_puts_the_run_on_the_sequence_clock() {
        let mut rows = run(
            &[
                (1, "a", FILE, Action::Write),
                (2, "c", FILE, Action::Write),
                (3, "b", FILE, read_action(Origin::Observed)),
            ],
            &[
                (1, Some((0.0, 1.0))),
                (2, Some((4.0, 6.0))),
                (3, Some((5.0, 9.0))),
                (4, None),
            ],
        );
        rows.add_pattern_write("4")
            .expect("a small run has few names");
        let run_id: Arc<str> = Arc::from("r");
        let found = rows.transfers(&run_id).expect("the run is consistent");
        assert_eq!(found.unfollowed_pattern_writes, 1);
        assert_eq!(sources(&rows), [source("2", "3", false)]);
    }

    #[test]
    fn the_write_of_an_event_that_also_deletes_the_file_is_the_later_change() {
        for actions in [
            [Action::Write, Action::Delete],
            [Action::Delete, Action::Write],
        ] {
            let rows = run(
                &[
                    (1, "a", FILE, actions[0]),
                    (1, "a", FILE, actions[1]),
                    (2, "b", FILE, read_action(Origin::Observed)),
                ],
                &untimed(2),
            );
            assert_eq!(sources(&rows), [source("1", "2", false)]);
        }
    }

    #[test]
    fn a_read_is_preferred_to_an_execute_and_a_strong_origin_to_a_weak_one() {
        let execute = Action::Read {
            effect: ReadEffect::Execute,
            origin: Origin::Declared,
            is_pattern: false,
        };
        for reads in [
            [
                execute,
                read_action(Origin::Declared),
                read_action(Origin::Inferred),
            ],
            [
                read_action(Origin::Inferred),
                read_action(Origin::Declared),
                execute,
            ],
        ] {
            let mut steps = vec![(1, "a", FILE, Action::Write)];
            steps.extend(reads.map(|action| (2, "b", FILE, action)));
            let rows = run(&steps, &untimed(2));
            let run_id: Arc<str> = Arc::from("r");
            let found = rows.transfers(&run_id).expect("the run is consistent");
            let kept: Vec<_> = found
                .transfers
                .iter()
                .map(|t| (t.read_effect, t.read_origin))
                .collect();
            assert_eq!(kept, [(ReadEffect::Read, Origin::Declared)]);
        }
    }

    #[test]
    fn a_pattern_read_takes_the_changed_files_of_its_namespace_that_match() {
        let pattern = Action::Read {
            effect: ReadEffect::Read,
            origin: Origin::Inferred,
            is_pattern: true,
        };
        let rows = run(
            &[
                (1, "a", "file://shared/n/one.csv", Action::Write),
                (1, "a", "file://shared/n/deep/two.csv", Action::Write),
                (1, "a", "file://shared/n/three.txt", Action::Write),
                (2, "b", "file://shared/n/*.csv", pattern),
            ],
            &untimed(2),
        );
        let run_id: Arc<str> = Arc::from("r");
        let found = rows.transfers(&run_id).expect("the run is consistent");
        let files: Vec<_> = found
            .transfers
            .iter()
            .map(|t| (t.resource.as_ref(), t.through_pattern))
            .collect();
        assert_eq!(files, [("file://shared/n/one.csv", true)]);
    }

    #[test]
    fn a_footprint_that_names_an_unknown_event_is_an_error() {
        let rows = run(&[(1, "a", FILE, Action::Write)], &[]);
        let run_id: Arc<str> = Arc::from("r");
        let problem = rows.transfers(&run_id).err().expect("event 1 is unknown");
        assert!(problem.contains("names event '1'"), "{problem}");
    }

    #[test]
    fn a_used_event_that_is_listed_twice_is_an_error() {
        let rows = run(&[(1, "a", FILE, Action::Write)], &[(1, None), (1, None)]);
        let run_id: Arc<str> = Arc::from("r");
        let problem = rows
            .transfers(&run_id)
            .err()
            .expect("event 1 is listed twice");
        assert!(problem.contains("more than once"), "{problem}");
    }
}
