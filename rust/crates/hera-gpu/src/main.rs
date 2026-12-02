//! `hera-gpu`: a one-shot GPU probe through NVML (DR-RUST-2 section 5.1).
//!
//! ```text
//! hera-gpu probe [--nvml-lib PATH]
//! ```
//!
//! `probe` prints one JSON object (schema version 1, see [`probe::Report`]) on stdout and exits:
//!
//! | Exit | Meaning |
//! |---|---|
//! | 0 | NVML answered (the GPU list may be empty), or NVML is not installed (`"nvml": "not_installed"`, empty list) |
//! | 1 | the report could not be written to stdout |
//! | 2 | bad command line; usage on stderr, nothing on stdout |
//! | 3 | NVML is installed but failed (`"nvml": "error"`); the reason is also on stderr |
//!
//! `capability.py` runs `hera-gpu probe` and falls back to `nvidia-smi` on any exit other than 0.
//! `--nvml-lib` loads NVML from a given path instead of the system's copy; the tests use it to
//! load `hera-nvml-stub`.
//!
//! `unsafe` is denied here and allowed only in the module `nvml::ffi` (section 6 item 2).

#![deny(unsafe_code)]

mod nvml;
mod probe;

use std::env;
use std::ffi::OsString;
use std::io::{self, Write};
use std::process::ExitCode;

use thiserror::Error;

use crate::nvml::NvmlError;
use crate::probe::Report;

const USAGE: &str = "usage: hera-gpu probe [--nvml-lib PATH]

Prints one JSON object describing the NVIDIA GPUs NVML reports.
  --nvml-lib PATH   load NVML from PATH instead of the system's copy";

const EXIT_OUTPUT_FAILED: u8 = 1;
const EXIT_USAGE: u8 = 2;
const EXIT_NVML_ERROR: u8 = 3;

/// What the command line asks for.
#[derive(Debug, PartialEq, Eq)]
enum Command {
    /// `--help` or `-h`: print the usage.
    Help,
    /// `probe`: probe through the NVML library at `library`.
    Probe { library: OsString },
}

/// Why the command line was refused.
#[derive(Debug, Error, PartialEq, Eq)]
enum UsageError {
    #[error("no command given")]
    MissingCommand,
    #[error("unknown argument {0:?}")]
    UnknownArgument(OsString),
    #[error("--nvml-lib needs a path")]
    MissingLibraryPath,
}

/// Parses the arguments after the program name. Refuses anything not in [`USAGE`].
fn parse_args(args: impl IntoIterator<Item = OsString>) -> Result<Command, UsageError> {
    let mut args = args.into_iter();
    let first = args.next().ok_or(UsageError::MissingCommand)?;
    match first.to_str() {
        Some("probe") => {}
        Some("--help" | "-h") => return Ok(Command::Help),
        _ => return Err(UsageError::UnknownArgument(first)),
    }
    let mut library = OsString::from(probe::DEFAULT_LIBRARY);
    while let Some(arg) = args.next() {
        if arg.to_str() == Some("--nvml-lib") {
            library = args.next().ok_or(UsageError::MissingLibraryPath)?;
        } else {
            return Err(UsageError::UnknownArgument(arg));
        }
    }
    Ok(Command::Probe { library })
}

/// Everything `main` can end with.
#[derive(Debug)]
enum Outcome {
    Help,
    Usage(UsageError),
    Probed(Result<Report, NvmlError>),
}

fn main() -> ExitCode {
    let outcome = match parse_args(env::args_os().skip(1)) {
        Ok(Command::Help) => Outcome::Help,
        Ok(Command::Probe { library }) => Outcome::Probed(probe::probe(&library)),
        Err(error) => Outcome::Usage(error),
    };
    finish(outcome)
}

/// The one place that turns an outcome into output and an exit code. Messages to stderr are
/// best effort: if stderr is closed there is nowhere left to report to.
fn finish(outcome: Outcome) -> ExitCode {
    let mut stderr = io::stderr().lock();
    match outcome {
        Outcome::Help => match writeln!(io::stdout().lock(), "{USAGE}") {
            Ok(()) => ExitCode::SUCCESS,
            Err(_) => ExitCode::from(EXIT_OUTPUT_FAILED),
        },
        Outcome::Usage(error) => {
            let _ = writeln!(stderr, "hera-gpu: {error}\n{USAGE}");
            ExitCode::from(EXIT_USAGE)
        }
        Outcome::Probed(Ok(report)) => print_report(&report, ExitCode::SUCCESS),
        Outcome::Probed(Err(error)) => {
            let _ = writeln!(stderr, "hera-gpu: {error}");
            print_report(&Report::failed(&error), ExitCode::from(EXIT_NVML_ERROR))
        }
    }
}

/// Writes `report` as one line of JSON on stdout and returns `code`, or exit 1 if the write
/// fails.
fn print_report(report: &Report, code: ExitCode) -> ExitCode {
    let mut stdout = io::stdout().lock();
    let written = serde_json::to_writer(&mut stdout, report)
        .map_err(io::Error::from)
        .and_then(|()| writeln!(stdout))
        .and_then(|()| stdout.flush());
    match written {
        Ok(()) => code,
        Err(_) => ExitCode::from(EXIT_OUTPUT_FAILED),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(list: &[&str]) -> Vec<OsString> {
        list.iter().map(OsString::from).collect()
    }

    #[test]
    fn probe_uses_the_system_library_by_default() {
        assert_eq!(
            parse_args(args(&["probe"])),
            Ok(Command::Probe {
                library: OsString::from(probe::DEFAULT_LIBRARY)
            })
        );
    }

    #[test]
    fn nvml_lib_overrides_the_library() {
        assert_eq!(
            parse_args(args(&["probe", "--nvml-lib", "/tmp/stub.so"])),
            Ok(Command::Probe {
                library: OsString::from("/tmp/stub.so")
            })
        );
    }

    #[test]
    fn help() {
        assert_eq!(parse_args(args(&["--help"])), Ok(Command::Help));
        assert_eq!(parse_args(args(&["-h"])), Ok(Command::Help));
    }

    #[test]
    fn refusals() {
        assert_eq!(parse_args(args(&[])), Err(UsageError::MissingCommand));
        assert_eq!(
            parse_args(args(&["probe", "--nvml-lib"])),
            Err(UsageError::MissingLibraryPath)
        );
        assert_eq!(
            parse_args(args(&["probe", "--json"])),
            Err(UsageError::UnknownArgument(OsString::from("--json")))
        );
        assert_eq!(
            parse_args(args(&["list"])),
            Err(UsageError::UnknownArgument(OsString::from("list")))
        );
    }
}
