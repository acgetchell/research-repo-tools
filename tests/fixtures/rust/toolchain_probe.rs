//! Compile once as the selected Cargo and once per forwarding launcher.

use std::{env, fs, process};

fn main() {
    let tool = env!("RRT_TEST_FORWARD");
    if tool.is_empty() {
        fs::write(env::var_os("RRT_CARGO_PROBE_MARKER").unwrap(), b"selected").unwrap();
    } else {
        let status = process::Command::new(tool)
            .args(env::args_os().skip(1))
            .status()
            .unwrap();
        process::exit(status.code().unwrap_or(1));
    }
}
