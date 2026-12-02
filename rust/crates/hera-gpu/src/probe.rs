//! The probe itself: ask NVML for every GPU and build the report `hera-gpu probe` prints.
//!
//! The fields are the ones `capability.py` reads from `nvidia-smi --query-gpu=name,
//! driver_version,memory.total,memory.free` (`parse_nvidia_smi_csv`), so either source fills the
//! same capability record. Memory is reported in bytes, exactly as NVML gives it; the Python side
//! rounds to whole MiB as `nvidia-smi` does.

use std::ffi::OsStr;

use serde::Serialize;

use crate::nvml::{Nvml, NvmlError};

/// Version of the JSON object printed on stdout. A change to its fields is a new version.
pub(crate) const SCHEMA_VERSION: u32 = 1;

/// The NVML library opened when no `--nvml-lib` is given. The name, not a path: it is looked for
/// only in the system's library directories, where the NVIDIA driver installs it, never in the
/// working directory or on `PATH` (`nvml::ffi`, rule 5). There is no NVML on macOS, so the name
/// is not opened there and the probe reports NVML as not installed.
#[cfg(windows)]
pub(crate) const DEFAULT_LIBRARY: &str = "nvml.dll";
/// The NVML library opened when no `--nvml-lib` is given (see the Windows variant).
#[cfg(not(windows))]
pub(crate) const DEFAULT_LIBRARY: &str = "libnvidia-ml.so.1";

/// What the probe found out about NVML itself.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum NvmlState {
    /// NVML answered; `gpus` lists what it reported (possibly nothing).
    Ok,
    /// The NVML library could not be opened. `gpus` is empty.
    NotInstalled,
    /// NVML is present but failed; `error` says how. `gpus` is empty.
    Error,
}

/// One GPU as NVML reports it. A field is `null` when NVML says it is not supported.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct GpuReport {
    /// NVML's index of the GPU, from 0.
    pub(crate) index: u32,
    /// Product name, for example `NVIDIA GeForce RTX 4090`.
    pub(crate) name: Option<String>,
    /// Total memory, bytes.
    pub(crate) memory_total_bytes: Option<u64>,
    /// Free memory, bytes.
    pub(crate) memory_free_bytes: Option<u64>,
}

/// The JSON object `hera-gpu probe` prints, schema version [`SCHEMA_VERSION`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct Report {
    /// Always [`SCHEMA_VERSION`].
    pub(crate) schema_version: u32,
    /// Whether NVML answered.
    pub(crate) nvml: NvmlState,
    /// The driver version, for every GPU; `null` when not supported or not known.
    pub(crate) driver_version: Option<String>,
    /// The GPUs, in NVML's order.
    pub(crate) gpus: Vec<GpuReport>,
    /// Present only when `nvml` is `error`: which NVML call failed and with what status.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) error: Option<String>,
}

impl Report {
    /// The report for a machine where the NVML library cannot be opened.
    pub(crate) fn not_installed() -> Self {
        Self::empty(NvmlState::NotInstalled, None)
    }

    /// The report for an NVML failure.
    pub(crate) fn failed(error: &NvmlError) -> Self {
        Self::empty(NvmlState::Error, Some(error.to_string()))
    }

    fn empty(nvml: NvmlState, error: Option<String>) -> Self {
        Self {
            schema_version: SCHEMA_VERSION,
            nvml,
            driver_version: None,
            gpus: Vec::new(),
            error,
        }
    }
}

/// Probes every GPU through the NVML library at `library`.
///
/// Returns [`Report::not_installed`] when the library cannot be opened. Refuses with the first
/// NVML error otherwise; a field NVML does not support is `None`, not an error.
pub(crate) fn probe(library: &OsStr) -> Result<Report, NvmlError> {
    let Some(nvml) = Nvml::open(library)? else {
        return Ok(Report::not_installed());
    };
    let driver_version = nvml.driver_version()?;
    let gpus = (0..nvml.device_count()?)
        .map(|index| gpu_report(&nvml, index))
        .collect::<Result<Vec<_>, _>>()?;
    Ok(Report {
        schema_version: SCHEMA_VERSION,
        nvml: NvmlState::Ok,
        driver_version,
        gpus,
        error: None,
    })
}

/// Reads one GPU's name and memory.
fn gpu_report(nvml: &Nvml, index: u32) -> Result<GpuReport, NvmlError> {
    let device = nvml.device(index)?;
    let memory = device.memory()?;
    Ok(GpuReport {
        index,
        name: device.name()?,
        memory_total_bytes: memory.map(|m| m.total_bytes),
        memory_free_bytes: memory.map(|m| m.free_bytes),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn not_installed_serialises_without_an_error_field() {
        let json = serde_json::to_string(&Report::not_installed()).unwrap();
        assert_eq!(
            json,
            r#"{"schema_version":1,"nvml":"not_installed","driver_version":null,"gpus":[]}"#
        );
    }

    #[test]
    fn failure_names_the_function_and_status() {
        let report = Report::failed(&NvmlError::Call {
            function: "nvmlInit_v2",
            status: 9,
        });
        let json = serde_json::to_value(&report).unwrap();
        assert_eq!(json["nvml"], "error");
        assert_eq!(json["error"], "nvmlInit_v2 failed with NVML status 9");
        assert_eq!(json["gpus"], serde_json::json!([]));
    }

    #[test]
    fn a_missing_library_probes_as_not_installed() {
        let report = probe(OsStr::new("/nonexistent/hera/libnvidia-ml.so.1")).unwrap();
        assert_eq!(report, Report::not_installed());
    }
}
