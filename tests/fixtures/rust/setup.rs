// The standalone rustc probe runs before Cargo resolves the dependency.
#[cfg(feature = "cargo-update")]
pub use itoa;

fn main() {
    let unused = 1; // Supply a real unused_variables warning to clippy-sarif.
    println!("native setup works");
}
