//! Cargo compiles this source separately for each example and feature set.
use std::{env, fs, io, process, thread, time::Duration};

fn main() -> io::Result<()> {
    let name = env!("CARGO_BIN_NAME");
    let message = match name {
        "flat" if cfg!(feature = "ordinary") => "ordinary café",
        "diagnostics" if cfg!(feature = "diagnostics") => "real diagnostics",
        "diagnostics" => "stub",
        "nested" if cfg!(feature = "ordinary") => name,
        "gated" if cfg!(feature = "gated") && !cfg!(feature = "ordinary") => name,
        _ => panic!("wrong features for {name}"),
    };
    let record = if name == "flat" {
        let args: Vec<_> = env::args().skip(1).collect();
        let mode = args.first().map(String::as_str);
        let mut output = fs::File::open("example.log")?;
        match mode {
            Some("stdout") => io::copy(&mut output, &mut io::stdout())?,
            _ => io::copy(&mut output, &mut io::stderr())?,
        };
        match mode {
            Some("fail") => process::exit(23),
            Some("wait") => {
                thread::sleep(Duration::from_secs(30));
                fs::write("survived", "bad")?;
            }
            _ => {}
        }
        args.join("|")
    } else {
        message.into()
    };
    println!("{message}");
    fs::write(format!("{name}-ran"), record)
}
