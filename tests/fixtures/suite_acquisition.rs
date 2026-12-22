//! Bind each compiled executable to its revision and replay the corresponding test samples.
#![cfg_attr(any(old, doc), doc = include_str!("README.md"))]

use std::io::{self, Write};
use std::{convert::TryInto, env, fs, path::PathBuf};

fn main() -> io::Result<()> {
    let [suite, action, log]: [String; 3] =
        env::args().skip(1).collect::<Vec<_>>().try_into().unwrap();
    let revision = include_str!("revision");
    let mut calls = fs::OpenOptions::new().create(true).append(true).open(log)?;
    writeln!(calls, "{suite} {action} {revision}")?;
    match action.as_str() {
        "list" => println!("{suite}/case: benchmark"),
        "gate" => assert_eq!(fs::read(format!("input-{suite}.json"))?, b"[1, 2]\r\n"),
        "measure" => {
            let target = PathBuf::from(env::var_os("CRITERION_HOME").unwrap())
                .join(&suite)
                .join("new");
            fs::create_dir_all(&target)?;
            for entry in fs::read_dir(format!("samples/{revision}/{suite}"))? {
                let file = entry?;
                fs::copy(file.path(), target.join(file.file_name()))?;
            }
        }
        _ => panic!("unexpected action {}", action),
    }
    Ok(())
}
