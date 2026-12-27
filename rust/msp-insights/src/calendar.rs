//! Business-hours calendar (analysis/calendar.py), for the committed default
//! config plus an optional tenant layer.
//!
//! Durations are wall-clock differences of *local* naive datetimes, exactly as
//! the Python computes them: aware-datetime subtraction in one zone compares
//! the displayed clock, not the elapsed SI seconds, so a DST day inside a
//! working window still counts eight hours. Matching that is the point.

use chrono::{Datelike, Duration, LocalResult, NaiveDate, NaiveDateTime, TimeZone, Utc};
use chrono_tz::Tz;
use std::sync::OnceLock;
use std::collections::BTreeMap;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum HolidayKind {
    Full,
    Half,
}

#[derive(Clone)]
pub struct DayIndex {
    base: NaiveDate,
    /// Cumulative business micros strictly before day i (len = days + 1).
    prefix: Vec<i64>,
    /// Each day's working window in UTC micros; (MAX, MAX) when closed.
    win_start: Vec<i64>,
    win_end: Vec<i64>,
}

impl DayIndex {
    const FIRST_YEAR: i32 = 1990;
    const LAST_YEAR: i32 = 2100;

    fn build(calendar: &Calendar) -> Option<DayIndex> {
        calendar.window?;
        let base = NaiveDate::from_ymd_opt(Self::FIRST_YEAR, 1, 1)?;
        let last = NaiveDate::from_ymd_opt(Self::LAST_YEAR, 12, 31)?;
        let days = (last - base).num_days() as usize + 1;
        let mut prefix = Vec::with_capacity(days + 1);
        let mut win_start = Vec::with_capacity(days);
        let mut win_end = Vec::with_capacity(days);
        prefix.push(0);
        let mut day = base;
        for _ in 0..days {
            let window = calendar.window_for_day(day);
            let (start, end) = match window {
                Some((start, end)) => {
                    // A window that spills past its own day would break the
                    // per-day partition: fall back to the walk.
                    if start.date() != day || end.date() != day {
                        return None;
                    }
                    (calendar.to_utc(start), calendar.to_utc(end))
                }
                None => (i64::MAX, i64::MAX),
            };
            let span = if start == i64::MAX { 0 } else { (end - start).max(0) };
            win_start.push(start);
            win_end.push(end);
            prefix.push(prefix[prefix.len() - 1] + span);
            day += Duration::days(1);
        }
        Some(DayIndex {
            base,
            prefix,
            win_start,
            win_end,
        })
    }

    fn index_of(&self, date: NaiveDate) -> Option<usize> {
        let offset = (date - self.base).num_days();
        if offset < 0 || offset as usize >= self.win_start.len() {
            return None;
        }
        Some(offset as usize)
    }

    fn overlap(&self, day: usize, low: i64, high: i64) -> i64 {
        (high.min(self.win_end[day]) - low.max(self.win_start[day])).max(0)
    }

    fn hours(&self, first: NaiveDate, t1: i64, last: NaiveDate, t2: i64) -> f64 {
        let (i1, i2) = match (self.index_of(first), self.index_of(last)) {
            (Some(i1), Some(i2)) => (i1, i2),
            _ => return 0.0,
        };
        let micros = if i1 == i2 {
            self.overlap(i1, t1, t2)
        } else {
            self.overlap(i1, t1, i64::MAX)
                + (self.prefix[i2] - self.prefix[i1 + 1])
                + self.overlap(i2, i64::MIN, t2)
        };
        micros as f64 / 1e6 / 3600.0
    }
}

/// `analysis.calendar._fmt_window`: "09:00-17:00", or "off".
fn fmt_window(window: Option<(i64, i64)>) -> String {
    match window {
        None => String::from("off"),
        Some((start, end)) => format!(
            "{:02}:{:02}-{:02}:{:02}",
            start / 60,
            start % 60,
            end / 60,
            end % 60
        ),
    }
}

fn kind_name(kind: HolidayKind) -> &'static str {
    match kind {
        HolidayKind::Full => "full",
        HolidayKind::Half => "half",
    }
}

/// A JSON string literal the way `json.dumps` writes one (non-ASCII escaped).
fn json_string(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    out.push('"');
    for character in text.chars() {
        match character {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            character if (character as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", character as u32))
            }
            character if (character as u32) < 0x7f => out.push(character),
            character => {
                let mut buffer = [0u16; 2];
                for unit in character.encode_utf16(&mut buffer) {
                    out.push_str(&format!("\\u{unit:04x}"));
                }
            }
        }
    }
    out.push('"');
    out
}

fn json_option(value: Option<&str>) -> String {
    match value {
        Some(text) => json_string(text),
        None => String::from("null"),
    }
}

/// One configured vacation period (analysis.calendar.vacation_list's rows).
#[derive(Clone, Debug)]
pub struct Vacation {
    pub person: String,
    pub start: NaiveDate,
    pub end: NaiveDate,
    /// Calendar days in the inclusive range.
    pub days: i64,
    /// Working days the vacation covers (the time it costs).
    pub business_days: i64,
}

#[derive(Clone)]
pub struct Calendar {
    timezone: String,
    tz: Tz,
    weekdays: [bool; 8],
    window: Option<(i64, i64)>,
    /// Holidays, with the kind and the name the calendar id fingerprints.
    dated: BTreeMap<NaiveDate, (HolidayKind, Option<String>)>,
    recurring: BTreeMap<(u32, u32), (HolidayKind, Option<String>)>,
    /// person -> their vacation ranges, merged and sorted (analysis.calendar).
    vacations: BTreeMap<String, Vec<(NaiveDate, NaiveDate)>>,
    /// person -> their working window; `None` is "off" for that person.
    /// analysis.calendar's `overrides:` (one window for everyone by default).
    overrides: BTreeMap<String, Option<(i64, i64)>>,
    /// The day table, built once: business seconds per local day plus their
    /// prefix, so a query is two lookups instead of a walk over every day
    /// between the two timestamps (the Python walks them, and a five-year span
    /// is 1,900 iterations per call).
    index: OnceLock<Option<DayIndex>>,
}

/// The fields of a flow mapping (`{a: b, c: d}`), or nothing.
fn flow_fields(text: &str) -> Vec<&str> {
    let text = text.trim();
    if !(text.starts_with('{') && text.ends_with('}')) {
        return Vec::new();
    }
    let inner = &text[1..text.len() - 1];
    if inner.trim().is_empty() {
        return Vec::new();
    }
    inner.split(',').map(|field| field.trim()).collect()
}

fn easter_sunday(year: i32) -> Result<NaiveDate, String> {
    let a = year % 19;
    let (b, c) = (year / 100, year % 100);
    let (d, e) = (b / 4, b % 4);
    let f = (b + 8) / 25;
    let g = (b - f + 1) / 3;
    let h = (19 * a + b - d - g + 15) % 30;
    let (i, k) = (c / 4, c % 4);
    let l = (32 + 2 * e + 2 * i - h - k) % 7;
    let m = (a + 11 * h + 22 * l) / 451;
    let month = (h + l - 7 * m + 114) / 31;
    let day = ((h + l - 7 * m + 114) % 31) + 1;
    NaiveDate::from_ymd_opt(year, month as u32, day as u32)
        .ok_or_else(|| format!("easter year {year} is not a representable Gregorian date"))
}

/// "09:00–17:00", "09:00-17:00", "9-17" -> (540, 1020) minutes; "off" -> None.
fn parse_window(text: &str) -> Result<Option<(i64, i64)>, String> {
    let text = text.trim();
    let lowered = text.to_ascii_lowercase();
    if matches!(lowered.as_str(), "off" | "none" | "closed" | "false" | "no") {
        return Ok(None);
    }
    let cleaned = text.replace(['–', '—'], "-");
    let (left, right) = cleaned
        .split_once('-')
        .ok_or_else(|| format!("{text:?} is not a working window like 09:00-17:00"))?;
    let minutes = |part: &str| -> Result<i64, String> {
        let part = part.trim();
        let (hour, minute) = match part.split_once(':') {
            Some((hour, minute)) => (hour, minute),
            None => (part, "0"),
        };
        let hour: i64 = hour.parse().map_err(|_| format!("{text:?} has a bad hour"))?;
        let minute: i64 = minute.parse().map_err(|_| format!("{text:?} has a bad minute"))?;
        Ok(hour * 60 + minute)
    };
    let start = minutes(left)?;
    let end = minutes(right)?;
    if end <= start {
        return Err(format!("{text:?} ends before it starts"));
    }
    Ok(Some((start, end)))
}

fn unquote(value: &str) -> String {
    let value = value.trim();
    let value = value.trim_end_matches(',');
    if (value.starts_with('"') && value.ends_with('"') && value.len() >= 2)
        || (value.starts_with('\'') && value.ends_with('\'') && value.len() >= 2)
    {
        value[1..value.len() - 1].to_string()
    } else {
        value.to_string()
    }
}

fn parse_list(value: &str) -> Vec<String> {
    let value = value.trim();
    let inner = value
        .strip_prefix('[')
        .and_then(|rest| rest.strip_suffix(']'))
        .unwrap_or(value);
    inner
        .split(',')
        .map(unquote)
        .filter(|item| !item.is_empty())
        .collect()
}

/// The committed default file's shape, which is all this reader accepts: flat
/// keys, a working_hours block, a holidays list of inline maps, an easter year
/// list. A tenant layer may carry the same keys; anything else is refused
/// rather than silently ignored, the way the Python refuses a bad config.
fn parse_calendar(text: &str, into: &mut Calendar, layer: &str) -> Result<(), String> {
    let mut section = String::new();
    let mut vacation_person: Option<String> = None;
    for raw_line in text.lines() {
        let line = match raw_line.split_once('#') {
            Some((code, _comment)) => code,
            None => raw_line,
        };
        if line.trim().is_empty() {
            continue;
        }
        let indented = line.starts_with(' ') || line.starts_with('\t');
        let line = line.trim();
        if !indented {
            if let Some((key, value)) = line.split_once(':') {
                let key = key.trim();
                let value = value.trim();
                section = key.to_string();
                match key {
                    "timezone" => {
                        into.timezone = unquote(value);
                        into.tz = into
                            .timezone
                            .parse()
                            .map_err(|_| format!("timezone {:?} is not a known IANA zone", into.timezone))?;
                    }
                    "weekdays" => {
                        let items = parse_list(value);
                        if items.is_empty() {
                            return Err(format!(
                                "{layer}: weekdays must be a non-empty list (1 = Monday)"
                            ));
                        }
                        let mut flags = [false; 8];
                        for item in items {
                            let day: usize = item.parse().map_err(|_| format!("weekday {item:?}"))?;
                            if !(1..=7).contains(&day) {
                                return Err(format!(
                                    "{layer}: weekday {day} is outside 1-7 (ISO, 1 = Monday)"
                                ));
                            }
                            flags[day] = true;
                        }
                        into.weekdays = flags;
                    }
                    "easter" => {
                        for item in parse_list(value) {
                            let year: i32 = item.parse().map_err(|_| format!("easter year {item:?}"))?;
                            let sunday = easter_sunday(year)?;
                            let good_friday = sunday
                                .checked_sub_signed(Duration::days(2))
                                .ok_or_else(|| format!("easter year {year} has no Good Friday"))?;
                            into.dated.insert(
                                sunday,
                                (
                                    HolidayKind::Full,
                                    Some(format!("ülestõusmispühad {year}")),
                                ),
                            );
                            into.dated.insert(
                                good_friday,
                                (HolidayKind::Full, Some(format!("suur reede {year}"))),
                            );
                        }
                    }
                    "working_hours" => {
                        // the flow form `working_hours: {default: "09:00-17:00"}`
                        for field in flow_fields(value) {
                            if let Some((key, value)) = field.split_once(':') {
                                if key.trim() == "default" {
                                    into.window = parse_window(&unquote(value))?;
                                }
                            }
                        }
                    }
                    "overrides" => {
                        for field in flow_fields(value) {
                            if let Some((key, value)) = field.split_once(':') {
                                into.overrides.insert(
                                    unquote(key.trim()),
                                    parse_window(&unquote(value))?,
                                );
                            }
                        }
                    }
                    "holidays" | "vacations" => {}
                    other => return Err(format!("{layer}: unsupported key {other:?}")),
                }
                continue;
            }
            continue;
        }
        match section.as_str() {
            "working_hours" => {
                if let Some((key, value)) = line.split_once(':') {
                    if key.trim() == "default" {
                        into.window = parse_window(&unquote(value))?;
                    }
                }
            }
            "holidays" => {
                let entry = line.trim_start_matches('-').trim();
                let entry = entry.trim_start_matches('{').trim_end_matches('}');
                let mut month_day: Option<(u32, u32)> = None;
                let mut date: Option<NaiveDate> = None;
                let mut kind = HolidayKind::Full;
                let mut name: Option<String> = None;
                for field in entry.split(',') {
                    let (key, value) = match field.split_once(':') {
                        Some(pair) => pair,
                        None => continue,
                    };
                    let value = unquote(value);
                    match key.trim() {
                        "month_day" => {
                            let (month, day) = value
                                .split_once('-')
                                .ok_or_else(|| format!("{layer}: month_day {value:?}"))?;
                            month_day = Some((
                                month.parse().map_err(|_| format!("{layer}: month_day {value:?}"))?,
                                day.parse().map_err(|_| format!("{layer}: month_day {value:?}"))?,
                            ));
                        }
                        "date" => {
                            date = Some(
                                NaiveDate::parse_from_str(&value, "%Y-%m-%d")
                                    .map_err(|_| format!("{layer}: date {value:?}"))?,
                            );
                        }
                        "type" => {
                            kind = match value.as_str() {
                                "half" => HolidayKind::Half,
                                _ => HolidayKind::Full,
                            }
                        }
                        "name"
                            if !value.is_empty() => {
                                name = Some(value);
                            }
                        _ => {}
                    }
                }
                if let Some(day) = date {
                    into.dated.insert(day, (kind, name));
                } else if let Some((month, day)) = month_day {
                    into.recurring.insert((month, day), (kind, name));
                }
            }
            "overrides" => {
                // ``overrides: {}`` is the committed default (none).
                if line == "{}" || line.is_empty() {
                    continue;
                }
                if let Some((key, value)) = line.split_once(':') {
                    into.overrides.insert(
                        unquote(key.trim()),
                        parse_window(&unquote(value))?,
                    );
                }
            }
            "vacations" => {
                // ``vacations: {}`` is the committed default (none).
                if line == "{}" || line.is_empty() {
                    continue;
                }
                let entry = line.trim_start_matches('-').trim();
                if entry.starts_with('{') {
                    let entry = entry.trim_start_matches('{').trim_end_matches('}');
                    let mut start: Option<NaiveDate> = None;
                    let mut end: Option<NaiveDate> = None;
                    for field in entry.split(',') {
                        let (key, value) = match field.split_once(':') {
                            Some(pair) => pair,
                            None => continue,
                        };
                        let value = unquote(value);
                        let day = NaiveDate::parse_from_str(&value, "%Y-%m-%d")
                            .map_err(|_| format!("{layer}: vacation date {value:?}"))?;
                        match key.trim() {
                            "start" => start = Some(day),
                            "end" => end = Some(day),
                            _ => {}
                        }
                    }
                    let person = vacation_person
                        .clone()
                        .ok_or_else(|| format!("{layer}: a vacation range with no person"))?;
                    let start = start.ok_or_else(|| format!("{layer}: a vacation with no start"))?;
                    let end = end.unwrap_or(start);
                    into.vacations.entry(person).or_default().push((start, end));
                } else if let Some((key, _rest)) = line.split_once(':') {
                    vacation_person = Some(unquote(key));
                }
            }
            _ => {}
        }
    }
    Ok(())
}

impl Calendar {
    pub fn load(default_path: &str, tenant_path: Option<&str>) -> Result<Calendar, String> {
        let mut calendar = Calendar {
            timezone: String::from("UTC"),
            tz: chrono_tz::UTC,
            weekdays: [false, true, true, true, true, true, false, false],
            window: Some((9 * 60, 17 * 60)),
            dated: BTreeMap::new(),
            recurring: BTreeMap::new(),
            vacations: BTreeMap::new(),
            overrides: BTreeMap::new(),
            index: OnceLock::new(),
        };
        let text = std::fs::read_to_string(default_path)
            .map_err(|error| format!("{default_path}: {error}"))?;
        parse_calendar(&text, &mut calendar, default_path)?;
        if let Some(path) = tenant_path {
            if std::path::Path::new(path).exists() {
                let text = std::fs::read_to_string(path).map_err(|error| format!("{path}: {error}"))?;
                parse_calendar(&text, &mut calendar, path)?;
            }
        }
        // Two overlapping ranges for one person must not be subtracted twice:
        // the Python asks "is this day inside any range", so the union is the
        // same answer, and the union keeps the pricing a single subtraction.
        for ranges in calendar.vacations.values_mut() {
            ranges.sort();
            let mut merged: Vec<(NaiveDate, NaiveDate)> = Vec::with_capacity(ranges.len());
            for (start, end) in ranges.iter().copied() {
                match merged.last_mut() {
                    Some((_last_start, last_end)) if start <= *last_end + Duration::days(1) => {
                        if end > *last_end {
                            *last_end = end;
                        }
                    }
                    _ => merged.push((start, end)),
                }
            }
            *ranges = merged;
        }
        Ok(calendar)
    }

    /// The default working window in minutes (`analysis.calendar.default_window`).
    pub fn default_window_range(&self) -> Option<(i64, i64)> {
        self.window
    }

    /// The default working window's length in hours, when the calendar has one.
    pub fn default_window_hours(&self) -> Option<f64> {
        self.window
            .map(|(start, end)| (end - start) as f64 / 60.0)
    }

    /// analysis.calendar.calendar_id: a short fingerprint of the *semantic*
    /// config (never a file path), so a holiday or vacation edit is visible as
    /// a changed id and a move of the same file is not.
    ///
    /// The digest is CPython's `json.dumps(payload, sort_keys=True,
    /// separators=(",", ":"))` — sorted keys, no spaces, and non-ASCII escaped —
    /// so this builds that exact byte string and hashes it.
    pub fn calendar_id(&self) -> String {
        use sha2::{Digest, Sha256};
        let mut out = String::from("{\"dated_holidays\":[");
        for (index, (day, (kind, name))) in self.dated.iter().enumerate() {
            if index > 0 {
                out.push(',');
            }
            out.push_str(&format!(
                "[{},{},{}]",
                json_string(&day.format("%Y-%m-%d").to_string()),
                json_string(kind_name(*kind)),
                json_option(name.as_deref())
            ));
        }
        out.push_str("],\"default_window\":");
        match self.window {
            Some((start, end)) => out.push_str(&format!("[{start},{end}]")),
            None => out.push_str("null"),
        }
        out.push_str(",\"overrides\":{");
        for (index, (person, window)) in self.overrides.iter().enumerate() {
            if index > 0 {
                out.push(',');
            }
            out.push_str(&json_string(person));
            out.push(':');
            match window {
                Some((start, end)) => out.push_str(&format!("[{start},{end}]")),
                None => out.push_str("null"),
            }
        }
        out.push_str("},\"recurring_holidays\":[");
        for (index, ((month, day), (kind, name))) in self.recurring.iter().enumerate() {
            if index > 0 {
                out.push(',');
            }
            out.push_str(&format!(
                "[{},{},{}]",
                json_string(&format!("{month:02}-{day:02}")),
                json_string(kind_name(*kind)),
                json_option(name.as_deref())
            ));
        }
        out.push_str(&format!("],\"timezone\":{}", json_string(&self.timezone)));
        out.push_str(",\"vacations\":{");
        for (index, (person, ranges)) in self.vacations.iter().enumerate() {
            if index > 0 {
                out.push(',');
            }
            out.push_str(&format!("{}:[", json_string(person)));
            for (position, (start, end)) in ranges.iter().enumerate() {
                if position > 0 {
                    out.push(',');
                }
                out.push_str(&format!(
                    "[{},{}]",
                    json_string(&start.format("%Y-%m-%d").to_string()),
                    json_string(&end.format("%Y-%m-%d").to_string())
                ));
            }
            out.push(']');
        }
        let weekdays: Vec<i64> = (1..=7)
            .filter(|day| self.weekdays[*day])
            .map(|day| day as i64)
            .collect();
        out.push_str(&format!(
            "}},\"weekdays\":[{}]}}",
            weekdays
                .iter()
                .map(|day| day.to_string())
                .collect::<Vec<String>>()
                .join(",")
        ));
        let mut hasher = Sha256::new();
        hasher.update(out.as_bytes());
        let digest = format!("{:x}", hasher.finalize());
        digest[..12].to_string()
    }

    pub fn timezone(&self) -> &str {
        &self.timezone
    }

    /// `analysis.calendar.Calendar.summary` for the shim court: the holiday
    /// table and the vacations the extension priced (what `calendar_spans`
    /// reads). `overrides` and `sources` are not retained by this loader, so
    /// they are stated empty rather than invented.
    pub fn summary_json(&self) -> serde_json::Value {
        let weekdays: Vec<i64> = (1..=7)
            .filter(|day| self.weekdays[*day])
            .map(|day| day as i64)
            .collect();
        let dated: Vec<serde_json::Value> = self
            .dated
            .iter()
            .map(|(day, (kind, name))| {
                serde_json::json!({
                    "date": day.format("%Y-%m-%d").to_string(),
                    "type": kind_name(*kind),
                    "name": name,
                })
            })
            .collect();
        let recurring: Vec<serde_json::Value> = self
            .recurring
            .iter()
            .map(|((month, day), (kind, name))| {
                serde_json::json!({
                    "month_day": format!("{month:02}-{day:02}"),
                    "type": kind_name(*kind),
                    "name": name,
                })
            })
            .collect();
        let vacations: Vec<serde_json::Value> = self
            .vacation_list()
            .iter()
            .map(|row| {
                serde_json::json!({
                    "person": row.person,
                    "start": row.start.format("%Y-%m-%d").to_string(),
                    "end": row.end.format("%Y-%m-%d").to_string(),
                    "days": row.days,
                    "business_days": row.business_days,
                })
            })
            .collect();
        serde_json::json!({
            "hours_mode": "business",
            "calendar_id": self.calendar_id(),
            "timezone": self.timezone,
            "weekdays": weekdays,
            "working_hours": {"default": fmt_window(self.window)},
            "overrides": self
                .overrides
                .iter()
                .map(|(person, window)| (person.clone(), fmt_window(*window)))
                .collect::<BTreeMap<String, String>>(),
            "holidays": {
                "dated": dated,
                "recurring": recurring,
                "count": self.dated.len() + self.recurring.len(),
            },
            "vacations": vacations,
            "sources": [],
            "assumption": self.describe(),
        })
    }

    pub fn describe(&self) -> String {
        let hours = match self.window {
            None => String::from("no working window (24/7)"),
            Some((start, end)) => {
                let window = format!(
                    "{:02}:{:02}-{:02}:{:02}",
                    start / 60,
                    start % 60,
                    end / 60,
                    end % 60
                );
                let monday_to_friday = self.weekdays[1..6].iter().all(|day| *day)
                    && !self.weekdays[6]
                    && !self.weekdays[7];
                if monday_to_friday {
                    format!("Mon–Fri {window}")
                } else {
                    window
                }
            }
        };
        format!(
            "business hours ({hours} {}; holidays and vacations excluded)",
            self.timezone
        )
    }

    fn holiday_kind(&self, day: NaiveDate) -> Option<HolidayKind> {
        if let Some((kind, _name)) = self.dated.get(&day) {
            return Some(*kind);
        }
        self.recurring
            .get(&(day.month(), day.day()))
            .map(|(kind, _name)| *kind)
    }

    fn window_for_day(&self, day: NaiveDate) -> Option<(NaiveDateTime, NaiveDateTime)> {
        self.window_for_day_for(None, day)
    }

    /// The person's working window on ``day``: their override, else the default.
    fn window_for_day_for(
        &self,
        person: Option<&str>,
        day: NaiveDate,
    ) -> Option<(NaiveDateTime, NaiveDateTime)> {
        let window = match person {
            Some(person) if self.overrides.contains_key(person) => {
                self.overrides.get(person).copied().flatten()?
            }
            _ => self.window?,
        };
        let weekday = day.weekday().number_from_monday() as usize;
        if !self.weekdays[weekday] {
            return None;
        }
        let (start, mut end) = window;
        match self.holiday_kind(day) {
            Some(HolidayKind::Full) => return None,
            Some(HolidayKind::Half) => end = start + (end - start) / 2,
            None => {}
        }
        let at = |minutes: i64| -> NaiveDateTime {
            let extra = minutes.div_euclid(24 * 60);
            let remainder = minutes.rem_euclid(24 * 60);
            (day + Duration::days(extra)).and_hms_opt(
                (remainder / 60) as u32,
                (remainder % 60) as u32,
                0,
            )
            .unwrap()
        };
        Some((at(start), at(end)))
    }

    /// The hours the calendar itself gives inside [t1, t2), vacations aside.
    fn hours_without_vacations(&self, person: Option<&str>, t1: i64, t2: i64) -> f64 {
        if t2 <= t1 {
            return 0.0;
        }
        if let Some(person) = person {
            if self.overrides.contains_key(person) {
                // an override is a different day table; the walk is exact and
                // the case is rare (a handful of people, a handful of spans)
                return self.business_hours_walk_for(Some(person), t1, t2);
            }
        }
        let index = self.index.get_or_init(|| DayIndex::build(self));
        match index {
            Some(index) => index.hours(
                self.local(t1).date(),
                t1,
                self.local(t2).date(),
                t2,
            ),
            None => self.business_hours_walk(t1, t2),
        }
    }

    /// The person's working hours inside [t1, t2), both naive-UTC microseconds.
    ///
    /// Two lookups in the day table instead of the Python's walk over every
    /// day in the span: a block that prices a five-year cycle pays 1,900
    /// iterations per call there and two array reads here. A vacation is the
    /// calendar's hours on those days removed — the day partition makes the
    /// difference exact, and the ranges are merged at load so none is counted
    /// twice.
    pub fn business_hours(&self, person: Option<&str>, t1: i64, t2: i64) -> f64 {
        let total = self.hours_without_vacations(person, t1, t2);
        let ranges = match person.and_then(|person| self.vacations.get(person)) {
            Some(ranges) if !ranges.is_empty() => ranges,
            _ => return total,
        };
        let mut removed = 0.0;
        for (start, end) in ranges {
            let low = self.day_start(*start).max(t1);
            let high = self.day_start(*end + Duration::days(1)).min(t2);
            if high > low {
                removed += self.hours_without_vacations(person, low, high);
            }
        }
        total - removed
    }

    /// analysis.calendar.business_hours(..., ignore_vacations=True): the time a
    /// person would have worked had they not booked the leave.
    pub fn business_hours_ignoring_vacations(&self, t1: i64, t2: i64) -> f64 {
        self.hours_without_vacations(None, t1, t2)
    }

    fn day_start(&self, day: NaiveDate) -> i64 {
        self.to_utc(day.and_hms_opt(0, 0, 0).unwrap())
    }

    /// analysis.calendar.day_bounds: ``[start 00:00, end+1 00:00)`` local time,
    /// as naive-UTC micros (the store's convention).
    pub fn day_bounds(&self, start: NaiveDate, end: NaiveDate) -> (i64, i64) {
        (
            self.day_start(start),
            self.day_start(end + Duration::days(1)),
        )
    }

    /// Working days in the inclusive date range, the vacation itself ignored.
    pub fn working_days(&self, person: Option<&str>, start: NaiveDate, end: NaiveDate) -> i64 {
        let mut total = 0i64;
        let mut day = start;
        while day <= end {
            if self.window_for_day_for(person, day).is_some() {
                total += 1;
            }
            day += Duration::days(1);
        }
        total
    }

    /// analysis.calendar.vacation_list: every period, sorted with its working days.
    pub fn vacation_list(&self) -> Vec<Vacation> {
        let mut rows: Vec<Vacation> = Vec::new();
        for (person, ranges) in &self.vacations {
            for (start, end) in ranges {
                rows.push(Vacation {
                    person: person.clone(),
                    start: *start,
                    end: *end,
                    days: (*end - *start).num_days() + 1,
                    business_days: self.working_days(Some(person), *start, *end),
                });
            }
        }
        rows.sort_by(|left, right| (left.start, &left.person).cmp(&(right.start, &right.person)));
        rows
    }

    /// analysis.calendar.business_hours as written: one iteration per day.
    pub fn business_hours_walk(&self, t1: i64, t2: i64) -> f64 {
        self.business_hours_walk_for(None, t1, t2)
    }

    fn business_hours_walk_for(&self, person: Option<&str>, t1: i64, t2: i64) -> f64 {
        if t2 <= t1 {
            return 0.0;
        }
        let start = self.local(t1);
        let end = self.local(t2);
        let mut day = start.date();
        let last = end.date();
        let mut micros: i64 = 0;
        while day <= last {
            if let Some((low_bound, high_bound)) = self.window_for_day_for(person, day) {
                let low = low_bound.max(start);
                let high = high_bound.min(end);
                if high > low {
                    micros += (high - low).num_microseconds().unwrap_or(0);
                }
            }
            day += Duration::days(1);
        }
        micros as f64 / 1e6 / 3600.0
    }

    /// A local wall-clock instant as UTC micros (the day table's unit).
    fn to_utc(&self, naive: NaiveDateTime) -> i64 {
        match self.tz.from_local_datetime(&naive) {
            LocalResult::Single(value) => value.timestamp_micros(),
            LocalResult::Ambiguous(first, _second) => first.timestamp_micros(),
            // A non-existent local time (the spring-forward gap): shift by an
            // hour, which is the same wall clock the calendar would show.
            LocalResult::None => self
                .tz
                .from_local_datetime(&(naive - Duration::hours(1)))
                .earliest()
                .map(|value| value.timestamp_micros())
                .unwrap_or_else(|| naive.and_utc().timestamp_micros()),
        }
    }

    /// Compare the day table with the day walk over random spans, for
    /// `--check-calendar`. Returns (mismatches, worst absolute difference).
    pub fn check_day_index(&self, samples: usize) -> (usize, f64) {
        let mut state: u64 = 0x9E3779B97F4A7C15;
        let mut next = move || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        let base = chrono::NaiveDate::from_ymd_opt(2015, 1, 1)
            .unwrap()
            .and_hms_opt(0, 0, 0)
            .unwrap()
            .and_utc()
            .timestamp_micros();
        let span = 12i64 * 365 * 24 * 3600 * 1_000_000;
        let mut mismatches = 0usize;
        let mut worst: f64 = 0.0;
        for _ in 0..samples {
            let t1 = base + (next() % span as u64) as i64;
            let t2 = t1 + ((next() % (60 * 24 * 3600 * 1_000_000u64)) as i64);
            let fast = self.business_hours(None, t1, t2);
            let slow = self.business_hours_walk(t1, t2);
            let delta = (fast - slow).abs();
            if delta > 1e-9 {
                mismatches += 1;
                if delta > worst {
                    worst = delta;
                }
            }
        }
        (mismatches, worst)
    }

    fn local(&self, micros: i64) -> NaiveDateTime {
        let utc = Utc.timestamp_micros(micros).single().unwrap_or_default();
        utc.with_timezone(&self.tz).naive_local()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base_calendar() -> Calendar {
        Calendar::load(
            concat!(env!("CARGO_MANIFEST_DIR"), "/../../config/calendar.default.yaml"),
            None,
        )
        .unwrap()
    }

    #[test]
    fn easter_dates_match_the_anonymous_gregorian_algorithm() {
        for (year, month, day) in [(2025, 4, 20), (2026, 4, 5), (2027, 3, 28), (2028, 4, 16)] {
            assert_eq!(
                easter_sunday(year).unwrap(),
                NaiveDate::from_ymd_opt(year, month, day).unwrap()
            );
        }
    }

    #[test]
    fn json_string_matches_cpython_json_dumps() {
        // Golden cases from CPython's json.dumps(value) with ensure_ascii=True.
        let cases: &[(&str, &str)] = &[
            ("plain", "\"plain\""),
            ("a\"b\\c", "\"a\\\"b\\\\c\""),
            ("line\nfeed\ttab\r", "\"line\\nfeed\\ttab\\r\""),
            ("\u{1}\u{1f}", "\"\\u0001\\u001f\""),
            ("ülesõus–x", "\"\\u00fcles\\u00f5us\\u2013x\""),
            ("emoji 😀", "\"emoji \\ud83d\\ude00\""),
            ("\u{2028}", "\"\\u2028\""),
            ("\u{7f}", "\"\\u007f\""),
        ];
        for (text, expected) in cases {
            assert_eq!(json_string(text), *expected, "case {text:?}");
        }
    }

    #[test]
    fn calendar_id_matches_the_python_fingerprint() {
        let default = base_calendar();
        assert_eq!(default.calendar_id(), "40e04221083c");

        let mut dated = BTreeMap::new();
        dated.insert(
            NaiveDate::from_ymd_opt(2026, 1, 1).unwrap(),
            (HolidayKind::Full, Some(String::from("uusaasta"))),
        );
        let mut recurring = BTreeMap::new();
        recurring.insert(
            (12, 24),
            (HolidayKind::Half, Some(String::from("jõululaupäev"))),
        );
        let mut overrides = BTreeMap::new();
        overrides.insert(String::from("alice"), Some((480, 960)));
        overrides.insert(String::from("bob"), None);
        let mut vacations = BTreeMap::new();
        vacations.insert(
            String::from("alice"),
            vec![(
                NaiveDate::from_ymd_opt(2026, 7, 6).unwrap(),
                NaiveDate::from_ymd_opt(2026, 7, 10).unwrap(),
            )],
        );
        let custom = Calendar {
            timezone: String::from("Europe/Tallinn"),
            tz: "Europe/Tallinn".parse().unwrap(),
            weekdays: [false, true, true, true, true, true, true, false],
            window: Some((540, 1050)),
            dated,
            recurring,
            vacations,
            overrides,
            index: OnceLock::new(),
        };
        assert_eq!(custom.calendar_id(), "1ff054d36cae");
    }

    #[test]
    fn the_supported_yaml_subset_parses_and_unknown_keys_are_refused() {
        let mut calendar = base_calendar();
        let text = r#"timezone: Europe/Tallinn
weekdays: [1, 2, 3, 4, 5]
working_hours: {default: "09:00-17:30"}
overrides: {alice: 08:00-16:00, bob: off}
holidays:
  - {date: 2026-01-01, type: full, name: uusaasta}
  - {month_day: 12-24, type: half, name: joululaupaev}
vacations:
  alice:
    - {start: 2026-07-06, end: 2026-07-10}
easter: [2026]
"#;
        parse_calendar(text, &mut calendar, "test").unwrap();
        assert_eq!(calendar.timezone(), "Europe/Tallinn");
        assert_eq!(calendar.default_window_range(), Some((540, 1050)));
        assert_eq!(
            calendar.overrides.get("alice"),
            Some(&Some((480, 960)))
        );
        assert_eq!(calendar.overrides.get("bob"), Some(&None));
        assert_eq!(
            calendar.dated.get(&NaiveDate::from_ymd_opt(2026, 1, 1).unwrap()),
            Some(&(HolidayKind::Full, Some(String::from("uusaasta"))))
        );
        assert!(calendar.weekdays[1] && calendar.weekdays[5] && !calendar.weekdays[6]);
        assert_eq!(calendar.recurring.get(&(12, 24)).map(|entry| entry.0), Some(HolidayKind::Half));
        assert_eq!(calendar.vacations.get("alice").map(Vec::len), Some(1));
        assert!(calendar
            .dated
            .contains_key(&NaiveDate::from_ymd_opt(2026, 4, 5).unwrap()));

        let mut other = base_calendar();
        let err = parse_calendar("nonsense: 1\n", &mut other, "test")
            .expect_err("an unsupported key must be refused");
        assert!(err.contains("unsupported key"), "{err}");
    }

    #[test]
    fn malformed_weekday_and_easter_values_are_refusals_not_panics() {
        let mut calendar = base_calendar();
        let err = parse_calendar("weekdays: [0]\n", &mut calendar, "test")
            .expect_err("weekday 0 must be refused");
        assert!(err.contains("weekday 0"), "{err}");
        let err = parse_calendar("weekdays: [8]\n", &mut calendar, "test")
            .expect_err("weekday 8 must be refused");
        assert!(err.contains("weekday 8"), "{err}");
        let err = parse_calendar("weekdays: []\n", &mut calendar, "test")
            .expect_err("an empty weekday list must be refused");
        assert!(err.contains("non-empty"), "{err}");
        let err = parse_calendar("easter: [999999999]\n", &mut calendar, "test")
            .expect_err("an unrepresentable easter year must be refused");
        assert!(err.contains("easter year"), "{err}");
    }
}
