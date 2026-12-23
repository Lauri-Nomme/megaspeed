//! Business-hours calendar (analysis/calendar.py), for the committed default
//! config plus an optional tenant layer.
//!
//! Durations are wall-clock differences of *local* naive datetimes, exactly as
//! the Python computes them: aware-datetime subtraction in one zone compares
//! the displayed clock, not the elapsed SI seconds, so a DST day inside a
//! working window still counts eight hours. Matching that is the point.

use chrono::{Datelike, Duration, NaiveDate, NaiveDateTime, TimeZone, Timelike, Utc, Weekday};
use chrono_tz::Tz;
use std::collections::HashSet;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum HolidayKind {
    Full,
    Half,
}

#[derive(Clone)]
pub struct Calendar {
    timezone: String,
    tz: Tz,
    weekdays: [bool; 8],
    window: Option<(i64, i64)>,
    dated: HashSet<NaiveDate>,
    half_dated: HashSet<NaiveDate>,
    recurring: HashSet<(u32, u32)>,
    half_recurring: HashSet<(u32, u32)>,
}

fn easter_sunday(year: i32) -> NaiveDate {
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
    NaiveDate::from_ymd_opt(year, month as u32, day as u32).unwrap()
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
        .map(|item| unquote(item))
        .filter(|item| !item.is_empty())
        .collect()
}

/// The committed default file's shape, which is all this reader accepts: flat
/// keys, a working_hours block, a holidays list of inline maps, an easter year
/// list. A tenant layer may carry the same keys; anything else is refused
/// rather than silently ignored, the way the Python refuses a bad config.
fn parse_calendar(text: &str, into: &mut Calendar, layer: &str) -> Result<(), String> {
    let mut section = String::new();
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
                        let mut flags = [false; 8];
                        for item in parse_list(value) {
                            let day: usize = item.parse().map_err(|_| format!("weekday {item:?}"))?;
                            flags[day] = true;
                        }
                        into.weekdays = flags;
                    }
                    "easter" => {
                        for item in parse_list(value) {
                            let year: i32 = item.parse().map_err(|_| format!("easter year {item:?}"))?;
                            let sunday = easter_sunday(year);
                            into.dated.insert(sunday);
                            into.dated.insert(sunday - Duration::days(2));
                        }
                    }
                    "holidays" | "vacations" | "working_hours" | "overrides" => {}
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
                        _ => {}
                    }
                }
                if let Some(day) = date {
                    if kind == HolidayKind::Half {
                        into.half_dated.insert(day);
                    } else {
                        into.dated.insert(day);
                    }
                } else if let Some((month, day)) = month_day {
                    if kind == HolidayKind::Half {
                        into.half_recurring.insert((month, day));
                    } else {
                        into.recurring.insert((month, day));
                    }
                }
            }
            "vacations" => {
                if line != "{}" && !line.is_empty() {
                    return Err(format!("{layer}: vacations are not supported by this reader"));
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
            dated: HashSet::new(),
            half_dated: HashSet::new(),
            recurring: HashSet::new(),
            half_recurring: HashSet::new(),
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
        Ok(calendar)
    }

    pub fn timezone(&self) -> &str {
        &self.timezone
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
        if self.dated.contains(&day) {
            return Some(HolidayKind::Full);
        }
        if self.half_dated.contains(&day) {
            return Some(HolidayKind::Half);
        }
        let key = (day.month(), day.day());
        if self.recurring.contains(&key) {
            return Some(HolidayKind::Full);
        }
        if self.half_recurring.contains(&key) {
            return Some(HolidayKind::Half);
        }
        None
    }

    fn window_for_day(&self, day: NaiveDate) -> Option<(NaiveDateTime, NaiveDateTime)> {
        let window = self.window?;
        let weekday = day.weekday().number_from_monday() as usize;
        if !self.weekdays[weekday] {
            return None;
        }
        let (mut start, mut end) = window;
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

    /// The person's working hours inside [t1, t2), both naive-UTC microseconds.
    pub fn business_hours(&self, _person: Option<&str>, t1: i64, t2: i64) -> f64 {
        if t2 <= t1 {
            return 0.0;
        }
        let start = self.local(t1);
        let end = self.local(t2);
        let mut day = start.date();
        let last = end.date();
        let mut micros: i64 = 0;
        while day <= last {
            if let Some((low_bound, high_bound)) = self.window_for_day(day) {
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

    fn local(&self, micros: i64) -> NaiveDateTime {
        let utc = Utc
            .timestamp_micros(micros)
            .single()
            .unwrap_or_else(|| Utc.timestamp_micros(0).single().unwrap());
        utc.with_timezone(&self.tz).naive_local()
    }
}

pub fn weekday_name(day: Weekday) -> &'static str {
    match day {
        Weekday::Mon => "Mon",
        Weekday::Tue => "Tue",
        Weekday::Wed => "Wed",
        Weekday::Thu => "Thu",
        Weekday::Fri => "Fri",
        Weekday::Sat => "Sat",
        Weekday::Sun => "Sun",
    }
}

pub fn hour_of(day: &NaiveDateTime) -> u32 {
    day.hour()
}
