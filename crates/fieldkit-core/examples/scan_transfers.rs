//! Run the transfer scan on a store and print what it found and how long it took.
//!
//! ```sh
//! cargo run --release --example scan_transfers -- data/store [RUN_ID]
//! ```
//!
//! The number of threads is the number of cores, or `RAYON_NUM_THREADS`.

use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Instant;

use fieldkit_core::flow::{ScanOptions, scan_transfers};

fn main() -> ExitCode {
    let mut arguments = std::env::args().skip(1);
    let Some(store_root) = arguments.next().map(PathBuf::from) else {
        eprintln!("usage: scan_transfers STORE [RUN_ID]");
        return ExitCode::FAILURE;
    };
    let run_id = arguments.next();
    let options = ScanOptions {
        run_id: run_id.as_deref(),
        ..ScanOptions::default()
    };
    let started = Instant::now();
    match scan_transfers(&store_root, &options) {
        Ok(scan) => {
            println!(
                "{} transfers, {} writes to a pattern not followed, {:.3} s on {} threads",
                scan.transfers.len(),
                scan.unfollowed_pattern_writes,
                started.elapsed().as_secs_f64(),
                rayon::current_num_threads(),
            );
            ExitCode::SUCCESS
        }
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
