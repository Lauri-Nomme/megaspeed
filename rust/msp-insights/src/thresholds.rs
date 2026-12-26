//! Shared user-visible thresholds and vocabulary.
//!
//! These were restated as literals in two to four modules; one definition
//! keeps the rule, the payload's `targets` block and the suggestion titles
//! quoting the same number. Model-level vocabulary (statuses, phases, review
//! actions, business hours per day) lives in `model`.

use crate::model::{CALENDAR, CI, READY, REVIEW};
pub const ASSUMPTION: &str = "wall-clock hours (no working-hours calendar configured)";

pub const TARGET_FIRST_REVIEW_HOURS: f64 = 24.0;
pub const TARGET_CYCLE_HOURS: f64 = 72.0;
pub const WAITING_WEEK_HOURS: f64 = 40.0;
pub const REVIEW_ROUND_CAP_TARGET: i64 = 2;
pub const SEGMENT_SHARE_TARGET: f64 = 0.25;
pub const SEGMENT_SHARE_CRITICAL: f64 = 0.40;
pub const CARRY_OVER_SHARE_TARGET: f64 = 0.10;
pub const POINT_CHURN_SHARE_TARGET: f64 = 0.10;
pub const WORKLOG_DELAY_TARGET_DAYS: f64 = 1.0;
pub const WORKLOG_LATE_SHARE_TARGET: f64 = 0.25;
pub const WORKLOG_RATIO_LOW: f64 = 0.5;
pub const WORKLOG_RATIO_HIGH: f64 = 2.0;
pub const MAX_STACK_DEPTH: i64 = 2;
pub const SENTINEL_TAIL_HOURS: f64 = 24.0;
pub const TOUCH_HOURS: f64 = 0.5;
pub const MIN_DELIVERIES: i64 = 10;
pub const PARENT_KEY_SHARE: f64 = 0.25;
pub const PARENT_KEY_MIN_PRS: i64 = 3;
pub const ACTIVE_PHASES: [&str; 2] = ["active", "rebasing"];
pub const TOUCH_ACTIVITIES: [&str; 8] = [
    "comment_added",
    "pr_approved",
    "pr_needs_work",
    "pr_unapproved",
    "pr_pushed",
    "rebased",
    "question_raised",
    "question_answered",
];
pub const SYNTHETIC: [&str; 4] = [REVIEW, CI, CALENDAR, READY];

pub const SENTINEL_WAIT_DEFINITION: &str = "sentinel wait = last peer answer → the sentinel's first response (approval, \
needs-work or comment), priced on the sentinel's calendar; the gate is \
precedence-aware, so the peer phase is not charged to them";
