//! Runs the `hera-gpu` binary against `hera-nvml-stub`, one scenario of DR-RUST-2 section 5.1 per
//! test: two GPUs, zero GPUs, an init error, a field reported as not available, and a library
//! that cannot be found. The stub picks its answers from `HERA_NVML_STUB_SCRIPT`, set per child.

use serde_json::{Value, json};
use support::{MIB, probe_stub, run, stub_path};

/// Helpers shared by the tests. Marked `cfg(test)` so the workspace's test allowances (unwrap,
/// expect) apply to them as they do to the `#[test]` functions.
#[cfg(test)]
mod support {
    use std::env::consts::{DLL_PREFIX, DLL_SUFFIX};
    use std::path::PathBuf;
    use std::process::{Command, Output};

    use serde_json::Value;

    pub(super) const MIB: u64 = 1024 * 1024;

    /// The stub shared library. Cargo builds it next to this test binary because `hera-gpu` names
    /// `hera-nvml-stub` as a dev-dependency.
    pub(super) fn stub_path() -> PathBuf {
        let exe = std::env::current_exe().unwrap();
        let path = exe
            .parent()
            .unwrap()
            .join(format!("{DLL_PREFIX}hera_nvml_stub{DLL_SUFFIX}"));
        assert!(
            path.is_file(),
            "stub library not built at {}",
            path.display()
        );
        path
    }

    pub(super) fn run(args: &[&str], script: Option<&str>) -> Output {
        let mut command = Command::new(env!("CARGO_BIN_EXE_hera-gpu"));
        command.args(args).env_remove("HERA_NVML_STUB_SCRIPT");
        if let Some(script) = script {
            command.env("HERA_NVML_STUB_SCRIPT", script);
        }
        command.output().unwrap()
    }

    /// `hera-gpu probe --nvml-lib <stub>` under `script`: exit code and the parsed stdout.
    pub(super) fn probe_stub(script: &str) -> (i32, Value) {
        let stub = stub_path();
        let out = run(
            &["probe", "--nvml-lib", stub.to_str().unwrap()],
            Some(script),
        );
        let stdout = String::from_utf8(out.stdout).unwrap();
        assert_eq!(stdout.lines().count(), 1, "one line of JSON: {stdout:?}");
        (
            out.status.code().unwrap(),
            serde_json::from_str(&stdout).unwrap(),
        )
    }
}

#[test]
fn two_gpus() {
    let (code, report) = probe_stub("two-gpus");
    assert_eq!(code, 0);
    assert_eq!(
        report,
        json!({
            "schema_version": 1,
            "nvml": "ok",
            "driver_version": "550.54.14",
            "gpus": [
                {"index": 0, "name": "NVIDIA GeForce RTX 4090",
                 "memory_total_bytes": 24_564 * MIB + 123, "memory_free_bytes": 23_010 * MIB},
                {"index": 1, "name": "NVIDIA GeForce RTX 3060",
                 "memory_total_bytes": 12_288 * MIB, "memory_free_bytes": 11_000 * MIB},
            ],
        })
    );
}

#[test]
fn zero_gpus() {
    let (code, report) = probe_stub("zero-gpus");
    assert_eq!(code, 0);
    assert_eq!(
        report,
        json!({"schema_version": 1, "nvml": "ok", "driver_version": "550.54.14", "gpus": []})
    );
}

#[test]
fn init_error_exits_3_with_the_reason() {
    let stub = stub_path();
    let out = run(
        &["probe", "--nvml-lib", stub.to_str().unwrap()],
        Some("init-error"),
    );
    assert_eq!(out.status.code(), Some(3));
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(
        report,
        json!({
            "schema_version": 1,
            "nvml": "error",
            "driver_version": null,
            "gpus": [],
            "error": "nvmlInit_v2 failed with NVML status 9",
        })
    );
    let stderr = String::from_utf8(out.stderr).unwrap();
    assert_eq!(stderr, "hera-gpu: nvmlInit_v2 failed with NVML status 9\n");
}

#[test]
fn field_not_available_is_null_not_an_error() {
    let (code, report) = probe_stub("field-not-available");
    assert_eq!(code, 0);
    assert_eq!(report["nvml"], "ok");
    assert_eq!(report["driver_version"], Value::Null);
    assert_eq!(report["gpus"][0]["memory_total_bytes"], 24_564 * MIB + 123);
    assert_eq!(
        report["gpus"][1],
        json!({"index": 1, "name": "NVIDIA GeForce RTX 3060",
               "memory_total_bytes": null, "memory_free_bytes": null})
    );
}

#[test]
fn name_not_available_is_null_not_an_error() {
    let (code, report) = probe_stub("name-not-available");
    assert_eq!(code, 0);
    assert_eq!(
        report,
        json!({
            "schema_version": 1,
            "nvml": "ok",
            "driver_version": "550.54.14",
            "gpus": [
                {"index": 0, "name": null,
                 "memory_total_bytes": 24_564 * MIB + 123, "memory_free_bytes": 23_010 * MIB},
            ],
        })
    );
}

#[test]
fn the_default_library_is_never_taken_from_the_working_directory_or_path() {
    // A copy of the stub under NVML's own file name, in the child's working directory and first
    // on its PATH. Whatever this machine has (no NVML, or a real driver), the answer must not be
    // the stub's: no real GPU reports the 4090's 123 bytes over a whole MiB.
    let planted = std::path::Path::new(env!("CARGO_TARGET_TMPDIR")).join("planted-nvml");
    std::fs::create_dir_all(&planted).unwrap();
    let name = if cfg!(windows) {
        "nvml.dll"
    } else {
        "libnvidia-ml.so.1"
    };
    std::fs::copy(stub_path(), planted.join(name)).unwrap();
    let path = std::env::var_os("PATH").unwrap_or_default();
    let path =
        std::env::join_paths(std::iter::once(planted.clone()).chain(std::env::split_paths(&path)))
            .unwrap();
    let out = std::process::Command::new(env!("CARGO_BIN_EXE_hera-gpu"))
        .arg("probe")
        .current_dir(&planted)
        .env("PATH", path)
        .env("HERA_NVML_STUB_SCRIPT", "two-gpus")
        .env_remove("LD_LIBRARY_PATH")
        .env_remove("DYLD_LIBRARY_PATH")
        .env_remove("DYLD_FALLBACK_LIBRARY_PATH")
        .output()
        .unwrap();
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    let (_, stub) = probe_stub("two-gpus");
    assert_ne!(report, stub);
    assert_ne!(report["gpus"][0]["memory_total_bytes"], 24_564 * MIB + 123);
}

#[test]
fn an_unknown_script_is_an_nvml_error() {
    let (code, report) = probe_stub("no-such-script");
    assert_eq!(code, 3);
    assert_eq!(report["error"], "nvmlInit_v2 failed with NVML status 999");
}

#[test]
fn library_not_found_is_not_installed_and_exit_0() {
    let out = run(
        &["probe", "--nvml-lib", "/nonexistent/hera/libnvidia-ml.so.1"],
        None,
    );
    assert_eq!(out.status.code(), Some(0));
    assert!(out.stderr.is_empty());
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(
        report,
        json!({"schema_version": 1, "nvml": "not_installed", "driver_version": null, "gpus": []})
    );
}

#[test]
fn a_library_without_nvml_functions_is_an_nvml_error() {
    // The C library is loadable everywhere these tests run and exports no NVML function.
    let libc = if cfg!(target_os = "macos") {
        "/usr/lib/libSystem.B.dylib"
    } else if cfg!(windows) {
        "kernel32.dll"
    } else {
        "libc.so.6"
    };
    let out = run(&["probe", "--nvml-lib", libc], None);
    assert_eq!(out.status.code(), Some(3));
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["nvml"], "error");
    assert_eq!(
        report["error"],
        "the NVML library does not export nvmlInit_v2"
    );
}

#[test]
fn bad_command_lines_exit_2_and_print_nothing_on_stdout() {
    for args in [
        &[][..],
        &["probe", "--nvml-lib"][..],
        &["probe", "--json"][..],
    ] {
        let out = run(args, None);
        assert_eq!(out.status.code(), Some(2), "{args:?}");
        assert!(out.stdout.is_empty(), "{args:?}");
        assert!(
            String::from_utf8(out.stderr)
                .unwrap()
                .contains("usage: hera-gpu probe")
        );
    }
}

#[test]
fn help_exits_0() {
    let out = run(&["--help"], None);
    assert_eq!(out.status.code(), Some(0));
    assert!(
        String::from_utf8(out.stdout)
            .unwrap()
            .starts_with("usage: hera-gpu probe")
    );
}
