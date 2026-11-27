//! Path patterns: a port of `fieldkit.resources.path_matches`.
//!
//! A pattern and a path are split at `/` and matched segment by segment. A `**` segment
//! stands for any number of segments, also none. Every other segment follows the rules of
//! Python's `fnmatch.fnmatchcase`: `*` is any run of characters, `?` is one character and
//! `[...]` is a set of characters. None of them crosses a `/`.
//!
//! `fnmatch` defines a set through the regular expression it translates the set to. The
//! port keeps both steps, [`class_text`] and [`parse_class`], so that every corner case
//! gives the same answer: a leading `!` or `]`, ranges, empty ranges and a `[` that is
//! never closed.

/// Match a path against a pattern. See the module documentation for the rules.
pub fn path_matches(pattern: &str, path: &str) -> bool {
    PathPattern::new(pattern).matches(path)
}

/// A pattern that is ready to be matched against many paths.
#[derive(Debug, Clone)]
pub struct PathPattern {
    segments: Vec<Segment>,
}

impl PathPattern {
    pub fn new(pattern: &str) -> Self {
        Self {
            segments: pattern.split('/').map(Segment::new).collect(),
        }
    }

    pub fn matches(&self, path: &str) -> bool {
        let names: Vec<&str> = path.split('/').collect();
        sequence_matches(
            &self.segments,
            &names,
            |segment| matches!(segment, Segment::AnyDepth),
            |segment, name| segment.matches(name),
        )
    }
}

#[derive(Debug, Clone)]
enum Segment {
    /// `**`: any number of path segments.
    AnyDepth,
    /// A segment without `*`, `?` or a set.
    Literal(String),
    Glob(Vec<Token>),
}

impl Segment {
    fn new(text: &str) -> Self {
        if text == "**" {
            return Segment::AnyDepth;
        }
        let pattern: Vec<char> = text.chars().collect();
        let tokens = tokens(&pattern);
        let literal: Option<String> = tokens
            .iter()
            .map(|token| match token {
                Token::Char(character) => Some(*character),
                _ => None,
            })
            .collect();
        match literal {
            Some(literal) => Segment::Literal(literal),
            None => Segment::Glob(tokens),
        }
    }

    /// Whether one path segment matches. `AnyDepth` is handled by the caller.
    fn matches(&self, name: &str) -> bool {
        match self {
            Segment::AnyDepth => true,
            Segment::Literal(literal) => literal == name,
            Segment::Glob(tokens) => {
                let characters: Vec<char> = name.chars().collect();
                sequence_matches(
                    tokens,
                    &characters,
                    |token| matches!(token, Token::AnyRun),
                    |token, character| token.matches(*character),
                )
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
enum Token {
    Char(char),
    /// `?`
    AnyChar,
    /// `*`
    AnyRun,
    Class(CharClass),
}

impl Token {
    /// Whether one character matches. `AnyRun` is handled by the caller.
    fn matches(&self, character: char) -> bool {
        match self {
            Token::Char(expected) => *expected == character,
            Token::AnyChar | Token::AnyRun => true,
            Token::Class(class) => class.contains(character),
        }
    }
}

/// A set of characters, as inclusive ranges of code points.
#[derive(Debug, Clone, PartialEq)]
struct CharClass {
    negated: bool,
    ranges: Vec<(char, char)>,
}

impl CharClass {
    fn contains(&self, character: char) -> bool {
        let listed = self
            .ranges
            .iter()
            .any(|(low, high)| (*low..=*high).contains(&character));
        listed != self.negated
    }
}

/// Match a sequence against a pattern whose items each take one element, except the runs,
/// which take any number of elements.
///
/// The search keeps one point to return to: the last run, and how many elements it took.
/// That is enough, because a run that takes as few elements as possible leaves the most
/// choices to the items after it.
fn sequence_matches<P, T>(
    pattern: &[P],
    input: &[T],
    is_run: impl Fn(&P) -> bool,
    matches: impl Fn(&P, &T) -> bool,
) -> bool {
    let mut at_pattern = 0;
    let mut at_input = 0;
    // The pattern index after the last run, and the input index at which the run ends.
    let mut last_run: Option<(usize, usize)> = None;
    while at_input < input.len() {
        match pattern.get(at_pattern) {
            Some(item) if is_run(item) => {
                at_pattern += 1;
                last_run = Some((at_pattern, at_input));
            }
            Some(item) if matches(item, &input[at_input]) => {
                at_pattern += 1;
                at_input += 1;
            }
            _ => match last_run {
                Some((after_run, run_end)) => {
                    at_pattern = after_run;
                    at_input = run_end + 1;
                    last_run = Some((after_run, run_end + 1));
                }
                None => return false,
            },
        }
    }
    pattern[at_pattern..].iter().all(is_run)
}

/// Translate one segment of a pattern, as `fnmatch.translate` does.
fn tokens(pattern: &[char]) -> Vec<Token> {
    let mut tokens = Vec::new();
    let mut at = 0;
    while at < pattern.len() {
        let character = pattern[at];
        at += 1;
        match character {
            '*' => {
                if tokens.last() != Some(&Token::AnyRun) {
                    tokens.push(Token::AnyRun);
                }
            }
            '?' => tokens.push(Token::AnyChar),
            '[' => {
                // A `!` and then a `]` directly after the `[` belong to the set.
                let mut close = at;
                if pattern.get(close) == Some(&'!') {
                    close += 1;
                }
                if pattern.get(close) == Some(&']') {
                    close += 1;
                }
                while close < pattern.len() && pattern[close] != ']' {
                    close += 1;
                }
                if close >= pattern.len() {
                    tokens.push(Token::Char('['));
                } else {
                    tokens.push(Token::Class(set_class(&pattern[at..close])));
                    at = close + 1;
                }
            }
            _ => tokens.push(Token::Char(character)),
        }
    }
    tokens
}

/// The class of the set whose text between the brackets is `stuff`.
fn set_class(stuff: &[char]) -> CharClass {
    let mut text = class_text(stuff);
    match text.as_slice() {
        // An empty set matches no character.
        [] => CharClass {
            negated: false,
            ranges: Vec::new(),
        },
        // A negated empty set matches every character.
        ['!'] => CharClass {
            negated: true,
            ranges: Vec::new(),
        },
        _ => {
            if text[0] == '!' {
                text[0] = '^';
            } else if text[0] == '^' || text[0] == '[' {
                text.insert(0, '\\');
            }
            parse_class(&text)
        }
    }
}

/// The text of the regular expression class that `fnmatch.translate` writes for a set,
/// before it decides whether the set is negated.
fn class_text(stuff: &[char]) -> Vec<char> {
    let mut text = Vec::new();
    if stuff.contains(&'-') {
        let chunks = range_chunks(stuff);
        for (index, chunk) in chunks.iter().enumerate() {
            if index > 0 {
                // A hyphen between two chunks makes a range of the characters next to it.
                text.push('-');
            }
            for character in chunk {
                if matches!(character, '\\' | '-') {
                    text.push('\\');
                }
                text.push(*character);
            }
        }
    } else {
        for character in stuff {
            if *character == '\\' {
                text.push('\\');
            }
            text.push(*character);
        }
    }
    // `&&`, `~~` and `||` are set operations in a regular expression.
    let mut escaped = Vec::with_capacity(text.len());
    for character in text {
        if matches!(character, '&' | '~' | '|') {
            escaped.push('\\');
        }
        escaped.push(character);
    }
    escaped
}

/// Split a set at the hyphens that make ranges, and drop the ranges that are empty.
///
/// The last character of a chunk and the first character of the next chunk are the ends of
/// a range. A hyphen directly after the start of the set, or after the end of a range, is
/// an ordinary character.
fn range_chunks(stuff: &[char]) -> Vec<Vec<char>> {
    let mut chunks: Vec<Vec<char>> = Vec::new();
    let mut chunk_start = 0;
    let mut search_from = if stuff.first() == Some(&'!') { 2 } else { 1 };
    while let Some(hyphen) = (search_from..stuff.len()).find(|&index| stuff[index] == '-') {
        chunks.push(stuff[chunk_start..hyphen].to_vec());
        chunk_start = hyphen + 1;
        search_from = hyphen + 3;
    }
    let rest = &stuff[chunk_start..];
    match chunks.last_mut() {
        // The set ends with a hyphen: it is an ordinary character.
        Some(last) if rest.is_empty() => last.push('-'),
        _ => chunks.push(rest.to_vec()),
    }
    for index in (1..chunks.len()).rev() {
        let is_empty_range = match (chunks[index - 1].last(), chunks[index].first()) {
            (Some(low), Some(high)) => low > high,
            _ => false,
        };
        if is_empty_range {
            let after = chunks.remove(index);
            let before = &mut chunks[index - 1];
            before.pop();
            before.extend(after.into_iter().skip(1));
        }
    }
    chunks
}

/// Read the text of a regular expression class, as Python's `re` module does.
///
/// The text comes from [`class_text`]. It holds a `^` in first place for a negated class,
/// characters, characters behind a backslash, and hyphens between the two ends of a range.
fn parse_class(text: &[char]) -> CharClass {
    let (negated, members) = match text.split_first() {
        Some(('^', members)) => (true, members),
        _ => (false, text),
    };
    let mut ranges = Vec::new();
    let mut at = 0;
    while let Some(low) = next_member(members, &mut at) {
        if members.get(at) != Some(&'-') {
            ranges.push((low, low));
            continue;
        }
        at += 1;
        match next_member(members, &mut at) {
            Some(high) => ranges.push((low, high)),
            // A hyphen at the end of the class is an ordinary character.
            None => ranges.extend([(low, low), ('-', '-')]),
        }
    }
    CharClass { negated, ranges }
}

/// The next character of a class text, without the backslash that may protect it.
fn next_member(members: &[char], at: &mut usize) -> Option<char> {
    let mut character = *members.get(*at)?;
    *at += 1;
    if character == '\\'
        && let Some(protected) = members.get(*at)
    {
        character = *protected;
        *at += 1;
    }
    Some(character)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_literal_pattern_matches_only_the_same_path() {
        assert!(path_matches("/n/x.csv", "/n/x.csv"));
        assert!(!path_matches("/n/x.csv", "/n/y.csv"));
        assert!(!path_matches("/n/x.csv", "/n/x.csv/z"));
        assert!(path_matches("", ""));
        assert!(!path_matches("", "/"));
    }

    #[test]
    fn a_star_and_a_question_mark_stay_inside_one_segment() {
        assert!(path_matches("/n/*.csv", "/n/one.csv"));
        assert!(!path_matches("/n/*.csv", "/n/deep/four.csv"));
        assert!(path_matches("/n/*", "/n/"));
        assert!(!path_matches("/n/?", "/n/"));
        assert!(path_matches("/n/?.txt", "/n/é.txt"));
        assert!(!path_matches("/n/?", "/n//"));
        assert!(path_matches("/a*b*c", "/aXbXbYc"));
        assert!(!path_matches("/a*b*c", "/aXbXbY"));
    }

    #[test]
    fn a_double_star_segment_stands_for_any_number_of_segments() {
        assert!(path_matches("/n/**/x", "/n/x"));
        assert!(path_matches("/n/**/x", "/n/a/b/x"));
        assert!(!path_matches("/n/**/x", "/n/a/b/y"));
        assert!(path_matches("**", ""));
        assert!(path_matches("/n/**", "/n"));
        assert!(path_matches("**/**/x", "x"));
        assert!(path_matches("/**/b/**/b", "/b/a/b"));
        assert!(!path_matches("/**/b/**/b", "/a/b"));
    }

    #[test]
    fn more_than_two_stars_in_a_segment_are_one_star() {
        assert!(path_matches("/n/***", "/n/x"));
        assert!(!path_matches("/n/***", "/n/x/y"));
        assert!(path_matches("/n/a**b", "/n/aXb"));
    }

    #[test]
    fn a_set_matches_one_listed_character() {
        assert!(path_matches("/[abc]", "/b"));
        assert!(!path_matches("/[abc]", "/d"));
        assert!(path_matches("/[a-c]x", "/bx"));
        assert!(!path_matches("/[a-c]x", "/dx"));
        assert!(path_matches("/[!a-c]", "/d"));
        assert!(!path_matches("/[!a-c]", "/b"));
        assert!(!path_matches("/[^a]", "/b"));
        assert!(path_matches("/[^a]", "/^"));
    }

    #[test]
    fn a_bracket_or_a_hyphen_at_the_edge_of_a_set_is_an_ordinary_character() {
        assert!(path_matches("/[]]", "/]"));
        assert!(path_matches("/[!]]", "/a"));
        assert!(!path_matches("/[!]]", "/]"));
        assert!(path_matches("/[]-a]", "/^"));
        assert!(path_matches("/[-a]", "/-"));
        assert!(path_matches("/[a-]", "/-"));
        assert!(path_matches("/[!-a]", "/b"));
        assert!(!path_matches("/[!-a]", "/-"));
        assert!(path_matches("/[a-z-9]", "/-"));
        assert!(!path_matches("/[a-z-9]", "/5"));
    }

    #[test]
    fn a_set_that_is_never_closed_is_ordinary_text() {
        assert!(path_matches("/[abc", "/[abc"));
        assert!(path_matches("/[]", "/[]"));
        assert!(path_matches("/[!]", "/[!]"));
        assert!(!path_matches("/[abc", "/a"));
    }

    #[test]
    fn an_empty_range_matches_nothing_and_its_negation_everything() {
        assert!(!path_matches("/[z-a]", "/m"));
        assert!(!path_matches("/[z-a]", "/z"));
        assert!(path_matches("/[!z-a]", "/m"));
        assert!(path_matches("/[xz-a]", "/x"));
        assert!(!path_matches("/[xz-a]", "/z"));
    }

    #[test]
    fn a_backslash_in_a_set_is_an_ordinary_character() {
        assert!(path_matches("/[\\]", "/\\"));
        assert!(path_matches("/[\\-a]", "/^"));
        assert!(!path_matches("/[\\-a]", "/b"));
    }

    #[test]
    fn a_set_that_starts_with_a_removed_range_follows_fnmatch() {
        // `b-a` is an empty range. What is left starts with `!`, and fnmatch reads that as
        // a negation.
        assert!(!path_matches("/[b-a!x]", "/x"));
        assert!(path_matches("/[b-a!x]", "/y"));
        assert!(!path_matches("/[b-a!-z]", "/-"));
        assert!(path_matches("/[b-a!-z]", "/y"));
    }

    #[test]
    fn many_runs_do_not_take_exponential_time() {
        let pattern = format!("/{}x", "**/".repeat(30));
        let path = format!("/{}y", "a/".repeat(60));
        assert!(!path_matches(&pattern, &path));
        let name = format!("/{}b", "a".repeat(200));
        assert!(!path_matches(&format!("/{}c", "*a".repeat(40)), &name));
    }
}
