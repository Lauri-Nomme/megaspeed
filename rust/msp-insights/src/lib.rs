//! The insights port as a library.
//!
//! The standalone binary and the PyO3 extension both link this crate, so the
//! court, the blocks and the body are compiled once.

pub mod aging;
pub mod batch;
pub mod blocking;
pub mod blocks;
pub mod calendar;
pub mod cycle;
pub mod delivery;
pub mod duck;
pub mod facts;
pub mod guard;
pub mod insights;
pub mod jira;
pub mod sources;
pub mod jira_adapter;
pub mod json;
pub mod legend;
pub mod load;
pub mod metrics;
pub mod model;
pub mod payload;
pub mod prpass;
pub mod rowpipe;
pub mod rows;
pub mod rules;
pub mod sentinels;
pub mod sprint;
pub mod sprint_lens;
pub mod sprint_portfolio;
pub mod stability;
pub mod stack;
pub mod stats;
pub mod suggestions;
pub mod substrate;
pub mod survival;
pub mod thresholds;
pub mod threads;
pub mod worklog;
pub mod wtd;
pub mod yield_block;
pub mod pyapi;
pub mod query_samples;
pub mod queues;
