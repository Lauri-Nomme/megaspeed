//! The DuckDB C API, the subset this crate needs, against DuckDB 2.0's
//! libduckdb.so.
//!
//! Hand-written rather than the duckdb crate because that crate's newest
//! release bundles DuckDB 1.2.1, which refuses this store's storage version
//! (999). The C API is DuckDB's stable interface; the declarations below are
//! transcribed from the 2.0.0 duckdb.h, and only the types this binary reads
//! are wired up.

use std::ffi::{CStr, CString};
use std::os::raw::{c_char, c_void};
use std::ptr;

pub type Idx = u64;

#[repr(C)]
pub struct DuckdbDatabase {
    internal: *mut c_void,
}
#[repr(C)]
pub struct DuckdbConnection {
    internal: *mut c_void,
}
#[repr(C)]
pub struct DuckdbConfig {
    internal: *mut c_void,
}
#[repr(C)]
pub struct DuckdbDataChunk {
    internal: *mut c_void,
}
#[repr(C)]
pub struct DuckdbVector {
    internal: *mut c_void,
}

/// struct duckdb_result from duckdb.h: three idx_t counters and three
/// pointers. Passed by value to duckdb_fetch_chunk, as the C API does.
#[repr(C)]
#[derive(Clone, Copy)]
pub struct DuckdbResult {
    pub column_count: Idx,
    pub row_count: Idx,
    pub rows_changed: Idx,
    pub columns: *mut c_void,
    pub error_message: *mut c_char,
    pub internal_data: *mut c_void,
}

pub const DUCKDB_SUCCESS: i32 = 0;

extern "C" {
    fn duckdb_library_version() -> *const c_char;
    fn duckdb_open_ext(
        path: *const c_char,
        out_database: *mut *mut DuckdbDatabase,
        config: *mut DuckdbConfig,
        out_error: *mut *mut c_char,
    ) -> i32;
    fn duckdb_create_config(out_config: *mut *mut DuckdbConfig) -> i32;
    fn duckdb_set_config(
        config: *mut DuckdbConfig,
        name: *const c_char,
        option: *const c_char,
    ) -> i32;
    fn duckdb_destroy_config(config: *mut *mut DuckdbConfig);
    fn duckdb_close(database: *mut *mut DuckdbDatabase);
    fn duckdb_connect(
        database: *mut DuckdbDatabase,
        out_connection: *mut *mut DuckdbConnection,
    ) -> i32;
    fn duckdb_disconnect(connection: *mut *mut DuckdbConnection);
    fn duckdb_query(
        connection: *mut DuckdbConnection,
        query: *const c_char,
        out_result: *mut DuckdbResult,
    ) -> i32;
    fn duckdb_destroy_result(result: *mut DuckdbResult);
    fn duckdb_result_error(result: *mut DuckdbResult) -> *const c_char;
    fn duckdb_fetch_chunk(result: DuckdbResult) -> *mut DuckdbDataChunk;
    fn duckdb_destroy_data_chunk(chunk: *mut *mut DuckdbDataChunk);
    fn duckdb_data_chunk_get_size(chunk: *mut DuckdbDataChunk) -> Idx;
    fn duckdb_data_chunk_get_vector(chunk: *mut DuckdbDataChunk, column: Idx)
        -> *mut DuckdbVector;
    fn duckdb_vector_get_data(vector: *mut DuckdbVector) -> *mut c_void;
    fn duckdb_vector_get_validity(vector: *mut DuckdbVector) -> *mut u64;
    fn duckdb_free(ptr: *mut c_void);
}

pub struct Duckdb {
    db: *mut DuckdbDatabase,
    con: *mut DuckdbConnection,
}

/// One cell, in the storage form the reader wants.
#[derive(Clone, Debug, PartialEq)]
pub enum Val {
    Null,
    Int(i64),
    Float(f64),
    Text(String),
    Bool(bool),
}

impl Val {
    pub fn text(&self) -> String {
        match self {
            Val::Null => String::new(),
            Val::Text(s) => s.clone(),
            Val::Int(i) => i.to_string(),
            Val::Float(f) => f.to_string(),
            Val::Bool(b) => b.to_string(),
        }
    }
    pub fn int(&self) -> i64 {
        match self {
            Val::Int(i) => *i,
            Val::Float(f) => *f as i64,
            Val::Bool(b) => *b as i64,
            _ => 0,
        }
    }
    pub fn opt_int(&self) -> Option<i64> {
        match self {
            Val::Null => None,
            other => Some(other.int()),
        }
    }
    pub fn float(&self) -> f64 {
        match self {
            Val::Float(f) => *f,
            Val::Int(i) => *i as f64,
            _ => 0.0,
        }
    }
    pub fn is_null(&self) -> bool {
        matches!(self, Val::Null)
    }
}

/// How to read one result column.
#[derive(Clone, Copy, PartialEq)]
pub enum Col {
    Text,
    Int,
    Float,
    Bool,
    /// Timestamp as microseconds since the epoch (the query selects epoch_us).
    Micros,
}

pub struct Query {
    result: DuckdbResult,
    chunk: *mut DuckdbDataChunk,
    types: Vec<Col>,
    row: usize,
    size: usize,
    done: bool,
}

impl Duckdb {
    pub fn open_read_only(path: &str) -> Result<Duckdb, String> {
        // The declarations below are a transcription of one header, and
        // `duckdb_result` crosses the ABI **by value**: a different library is
        // not a compatibility question, it is silent memory corruption. Refuse
        // before touching anything the library owns.
        check_library_version()?;
        unsafe {
            let cpath = CString::new(path).map_err(|e| e.to_string())?;
            let mut config: *mut DuckdbConfig = ptr::null_mut();
            if duckdb_create_config(&mut config) != DUCKDB_SUCCESS || config.is_null() {
                return Err("duckdb_create_config failed".into());
            }
            let mode = CString::new("access_mode").unwrap();
            let read_only = CString::new("READ_ONLY").unwrap();
            if duckdb_set_config(config, mode.as_ptr(), read_only.as_ptr()) != DUCKDB_SUCCESS {
                let mut dead = config;
                duckdb_destroy_config(&mut dead);
                return Err("configuring READ_ONLY failed".into());
            }
            let mut db: *mut DuckdbDatabase = ptr::null_mut();
            let mut err: *mut c_char = ptr::null_mut();
            let state = duckdb_open_ext(cpath.as_ptr(), &mut db, config, &mut err);
            let mut config_ref = config;
            duckdb_destroy_config(&mut config_ref);
            if state != DUCKDB_SUCCESS {
                let message = if err.is_null() {
                    "duckdb_open_ext failed".to_string()
                } else {
                    let text = CStr::from_ptr(err).to_string_lossy().into_owned();
                    duckdb_free(err as *mut c_void);
                    text
                };
                return Err(message);
            }
            let mut con: *mut DuckdbConnection = ptr::null_mut();
            if duckdb_connect(db, &mut con) != DUCKDB_SUCCESS {
                duckdb_close(&mut db);
                return Err("duckdb_connect failed".into());
            }
            Ok(Duckdb { db, con })
        }
    }

    /// Run one statement and return a cursor over its rows.
    pub fn query(&mut self, sql: &str, types: &[Col]) -> Result<Query, String> {
        unsafe {
            let csql = CString::new(sql).map_err(|e| e.to_string())?;
            let mut result = DuckdbResult {
                column_count: 0,
                row_count: 0,
                rows_changed: 0,
                columns: ptr::null_mut(),
                error_message: ptr::null_mut(),
                internal_data: ptr::null_mut(),
            };
            let state = duckdb_query(self.con, csql.as_ptr(), &mut result);
            if state != DUCKDB_SUCCESS {
                let err = duckdb_result_error(&mut result);
                let message = if err.is_null() {
                    "query failed".to_string()
                } else {
                    CStr::from_ptr(err).to_string_lossy().into_owned()
                };
                duckdb_destroy_result(&mut result);
                return Err(format!("{message}\n  sql: {}", &sql[..sql.len().min(200)]));
            }
            if let Err(error) = check_columns(result.column_count as usize, types.len()) {
                duckdb_destroy_result(&mut result);
                return Err(error);
            }
            Ok(Query {
                result,
                chunk: ptr::null_mut(),
                types: types.to_vec(),
                row: 0,
                size: 0,
                done: false,
            })
        }
    }
}

/// The query's result schema must match the reader's column list; a mismatch
/// is a refusal from `query()`, not a panic midway through iteration.
fn check_columns(count: usize, expected: usize) -> Result<(), String> {
    if count != expected {
        return Err(format!(
            "query returned {count} columns, reader expected {expected}"
        ));
    }
    Ok(())
}

impl Query {
    /// VARCHAR vectors hold 16-byte duckdb_string_t slots: a u32 length, then
    /// either 12 inline bytes (length <= 12) or an 8-byte pointer at offset 8.
    fn text_cell(&self, base: *const u8, row: usize) -> String {
        unsafe {
            let slot = base.add(row * 16);
            let length = ptr::read_unaligned(slot as *const u32) as usize;
            let bytes = if length <= 12 {
                std::slice::from_raw_parts(slot.add(4), length)
            } else {
                let pointer = ptr::read_unaligned(slot.add(8) as *const *const u8);
                std::slice::from_raw_parts(pointer, length)
            };
            String::from_utf8_lossy(bytes).into_owned()
        }
    }

    fn cell(&self, column: usize, row: usize) -> Val {
        unsafe {
            let vector = duckdb_data_chunk_get_vector(self.chunk, column as Idx);
            let validity = duckdb_vector_get_validity(vector);
            if !validity.is_null() {
                let word = *validity.add(row / 64);
                if word & (1u64 << (row % 64)) == 0 {
                    return Val::Null;
                }
            }
            let data = duckdb_vector_get_data(vector) as *const u8;
            match self.types[column] {
                Col::Int | Col::Micros => {
                    Val::Int(ptr::read_unaligned((data as *const i64).add(row)))
                }
                Col::Float => Val::Float(ptr::read_unaligned((data as *const f64).add(row))),
                Col::Bool => Val::Bool(*data.add(row) != 0),
                Col::Text => Val::Text(self.text_cell(data, row)),
            }
        }
    }
}

impl Iterator for Query {
    type Item = Vec<Val>;

    fn next(&mut self) -> Option<Vec<Val>> {
        unsafe {
            if self.done {
                return None;
            }
            if self.chunk.is_null() || self.row >= self.size {
                if !self.chunk.is_null() {
                    let mut old = self.chunk;
                    duckdb_destroy_data_chunk(&mut old);
                    self.chunk = ptr::null_mut();
                }
                let chunk = duckdb_fetch_chunk(self.result);
                if chunk.is_null() {
                    self.done = true;
                    return None;
                }
                let size = duckdb_data_chunk_get_size(chunk) as usize;
                if size == 0 {
                    let mut empty = chunk;
                    duckdb_destroy_data_chunk(&mut empty);
                    self.done = true;
                    return None;
                }
                self.chunk = chunk;
                self.size = size;
                self.row = 0;
            }
            let row = self.row;
            self.row += 1;
            let mut out = Vec::with_capacity(self.types.len());
            for column in 0..self.types.len() {
                out.push(self.cell(column, row));
            }
            Some(out)
        }
    }
}

impl Drop for Query {
    fn drop(&mut self) {
        unsafe {
            if !self.chunk.is_null() {
                let mut chunk = self.chunk;
                duckdb_destroy_data_chunk(&mut chunk);
            }
            let mut result = self.result;
            duckdb_destroy_result(&mut result);
        }
    }
}

impl Drop for Duckdb {
    fn drop(&mut self) {
        unsafe {
            duckdb_disconnect(&mut self.con);
            duckdb_close(&mut self.db);
        }
    }
}

pub fn library_version() -> String {
    unsafe {
        let pointer = duckdb_library_version();
        if pointer.is_null() {
            return String::from("unknown");
        }
        CStr::from_ptr(pointer).to_string_lossy().into_owned()
    }
}

/// The DuckDB release these declarations were transcribed from.
///
/// `DuckdbResult` is passed **by value** to `duckdb_fetch_chunk` and every
/// struct layout here is trusted, so the library has to be the one the header
/// describes. A patch release inside the line is the same ABI; another line is
/// silent corruption, which is why this is checked and not documented.
pub const HEADER_VERSION: &str = "2.0";

/// Whether a `duckdb_library_version()` string is the ABI the header describes:
/// `v2.0`, `v2.0.0`, `2.0.4`. The major.minor line is the comparison, because
/// that is the promise the header transcription relies on.
pub fn version_supported(version: &str) -> bool {
    let trimmed = version.trim().trim_start_matches(['v', 'V']);
    let mut expected = HEADER_VERSION.split('.');
    let mut got = trimmed.split('.');
    match (expected.next(), expected.next(), got.next(), got.next()) {
        (Some(major), Some(minor), Some(have_major), Some(have_minor)) => {
            have_major == major && have_minor == minor
        }
        _ => false,
    }
}

/// The refusal for a library from the wrong line, or the version on success.
///
/// Split from the linked-library read so the refusal itself is testable: there
/// is only one `libduckdb.so` in a test process, and a second library is not
/// needed to prove the message.
fn check_version(version: &str) -> Result<String, String> {
    if version_supported(version) {
        Ok(version.to_string())
    } else {
        Err(format!(
            "libduckdb.so reports {version:?}, but this build's C declarations were \
             transcribed from DuckDB {HEADER_VERSION} and `duckdb_result` is passed \
             by value: a different release is silent memory corruption, not an \
             incompatibility. Install DuckDB {HEADER_VERSION}.x (MSP_DUCKDB_DIR) and \
             rebuild the extension."
        ))
    }
}

/// The linked library's version, refused unless it is the header's line.
pub fn check_library_version() -> Result<String, String> {
    check_version(&library_version())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_column_count_mismatch_is_a_refusal_not_a_panic() {
        let err = check_columns(2, 3).expect_err("a mismatch must be refused");
        assert_eq!(err, "query returned 2 columns, reader expected 3");
        assert!(check_columns(3, 3).is_ok());
    }

    #[test]
    fn a_library_from_another_line_is_refused() {
        // The predicate, exercised without a second shared library.
        for version in ["v1.4.1", "v2.1.0", "v3.0.0", "v2", "", "unknown", "garbage"] {
            assert!(!version_supported(version), "{version:?} must not be supported");
            let refused = check_version(version).expect_err(version);
            assert!(
                refused.contains(HEADER_VERSION) && refused.contains("silent memory corruption"),
                "{refused}"
            );
        }
    }

    #[test]
    fn the_header_line_is_accepted_in_every_spelling() {
        for version in ["v2.0.0", "v2.0", "2.0.4", "V2.0.0"] {
            assert!(version_supported(version), "{version:?}");
            assert_eq!(check_version(version).unwrap(), version);
        }
    }

    #[test]
    fn the_linked_library_is_the_header_line() {
        let version = check_library_version()
            .unwrap_or_else(|error| panic!("the test build links another DuckDB: {error}"));
        assert_eq!(version, library_version());
        assert!(version.starts_with('v'), "{version:?}");
    }
}
