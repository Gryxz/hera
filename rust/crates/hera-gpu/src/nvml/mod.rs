//! A safe interface to the few NVML functions the probe needs.
//!
//! [`Nvml`] opens the library, initialises NVML, and shuts it down when dropped. Every call
//! returns either a value, `None` when NVML reports the field as not supported on this GPU, or an
//! [`NvmlError`]. The raw calls live in [`ffi`], the only module of the crate allowed to use
//! `unsafe`.

#[allow(unsafe_code)]
mod ffi;

use std::ffi::{CStr, OsStr};

use thiserror::Error;

/// `NVML_SUCCESS`.
const SUCCESS: ffi::Status = 0;
/// `NVML_ERROR_NOT_SUPPORTED`: the GPU or driver does not report this field.
const ERROR_NOT_SUPPORTED: ffi::Status = 3;

/// Why talking to NVML failed. Each variant names the NVML function involved.
#[derive(Debug, Error, PartialEq, Eq)]
pub(crate) enum NvmlError {
    /// The library opened but does not export a function the probe needs.
    #[error("the NVML library does not export {0}")]
    MissingFunction(&'static str),

    /// An NVML function returned an error status.
    #[error("{function} failed with NVML status {status}")]
    Call {
        /// The NVML function that failed.
        function: &'static str,
        /// The `nvmlReturn_t` value it returned.
        status: i32,
    },

    /// An NVML function reported success but wrote text without a terminating NUL.
    #[error("{0} returned text without a terminating NUL")]
    UnterminatedText(&'static str),
}

/// Turns an NVML status into `Ok(())` or [`NvmlError::Call`].
fn check(function: &'static str, status: ffi::Status) -> Result<(), NvmlError> {
    if status == SUCCESS {
        Ok(())
    } else {
        Err(NvmlError::Call { function, status })
    }
}

/// Like [`check`], but `Ok(false)` when the field is not supported, `Ok(true)` on success.
fn check_supported(function: &'static str, status: ffi::Status) -> Result<bool, NvmlError> {
    if status == ERROR_NOT_SUPPORTED {
        return Ok(false);
    }
    check(function, status).map(|()| true)
}

/// Reads the NUL-terminated text NVML wrote into `buffer`. Bytes that are not UTF-8 are
/// replaced, as Python's `errors="replace"` does. Refuses a buffer with no NUL.
fn text(function: &'static str, buffer: &[u8]) -> Result<String, NvmlError> {
    CStr::from_bytes_until_nul(buffer)
        .map(|text| text.to_string_lossy().into_owned())
        .map_err(|_| NvmlError::UnterminatedText(function))
}

/// Total and free memory of one GPU, in bytes, as `nvmlDeviceGetMemoryInfo` reports them.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Memory {
    /// Total memory, bytes.
    pub(crate) total_bytes: u64,
    /// Free memory, bytes.
    pub(crate) free_bytes: u64,
}

/// An open, initialised NVML. Dropping it calls `nvmlShutdown`.
#[derive(Debug)]
pub(crate) struct Nvml {
    api: ffi::Api,
}

impl Nvml {
    /// Opens the NVML library at `library` (a bare file name, looked for only in the system's
    /// library directories, or a path) and calls `nvmlInit_v2`.
    ///
    /// Returns `Ok(None)` when the library cannot be opened, which means NVML is not installed.
    /// Refuses when the library lacks a function the probe needs or when initialisation fails
    /// (for example, the driver is not loaded).
    pub(crate) fn open(library: &OsStr) -> Result<Option<Self>, NvmlError> {
        let Some(api) = ffi::Api::load(library)? else {
            return Ok(None);
        };
        check("nvmlInit_v2", api.init())?;
        Ok(Some(Self { api }))
    }

    /// The driver version (`nvmlSystemGetDriverVersion`), or `None` when not supported.
    pub(crate) fn driver_version(&self) -> Result<Option<String>, NvmlError> {
        const FUNCTION: &str = "nvmlSystemGetDriverVersion";
        let mut buffer: ffi::TextBuffer = [0; ffi::TEXT_BUFFER_LEN];
        if !check_supported(FUNCTION, self.api.driver_version(&mut buffer))? {
            return Ok(None);
        }
        text(FUNCTION, &buffer).map(Some)
    }

    /// The number of GPUs NVML sees (`nvmlDeviceGetCount_v2`).
    pub(crate) fn device_count(&self) -> Result<u32, NvmlError> {
        let mut count = 0;
        check("nvmlDeviceGetCount_v2", self.api.device_count(&mut count))?;
        Ok(count)
    }

    /// The GPU at `index` (`nvmlDeviceGetHandleByIndex_v2`). Refuses an index NVML does not
    /// know.
    pub(crate) fn device(&self, index: u32) -> Result<Device<'_>, NvmlError> {
        let handle = self
            .api
            .handle_by_index(index)
            .map_err(|status| NvmlError::Call {
                function: "nvmlDeviceGetHandleByIndex_v2",
                status,
            })?;
        Ok(Device {
            api: &self.api,
            handle,
        })
    }
}

impl Drop for Nvml {
    fn drop(&mut self) {
        // Nothing useful can be done if shutdown fails: the process is about to exit, and the
        // probe's answer has already been decided.
        let _status = self.api.shutdown();
    }
}

/// One GPU, borrowed from the [`Nvml`] that found it so it cannot outlive NVML's shutdown.
#[derive(Debug)]
pub(crate) struct Device<'a> {
    api: &'a ffi::Api,
    handle: ffi::DeviceHandle,
}

impl Device<'_> {
    /// The GPU's product name (`nvmlDeviceGetName`), or `None` when not supported.
    pub(crate) fn name(&self) -> Result<Option<String>, NvmlError> {
        const FUNCTION: &str = "nvmlDeviceGetName";
        let mut buffer: ffi::TextBuffer = [0; ffi::TEXT_BUFFER_LEN];
        if !check_supported(FUNCTION, self.api.device_name(self.handle, &mut buffer))? {
            return Ok(None);
        }
        text(FUNCTION, &buffer).map(Some)
    }

    /// Total and free memory (`nvmlDeviceGetMemoryInfo`), or `None` when not supported.
    pub(crate) fn memory(&self) -> Result<Option<Memory>, NvmlError> {
        let mut raw = ffi::RawMemory::default();
        if !check_supported(
            "nvmlDeviceGetMemoryInfo",
            self.api.memory_info(self.handle, &mut raw),
        )? {
            return Ok(None);
        }
        Ok(Some(Memory {
            total_bytes: raw.total,
            free_bytes: raw.free,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn check_maps_success_and_errors() {
        assert_eq!(check("f", SUCCESS), Ok(()));
        assert_eq!(
            check("f", 9),
            Err(NvmlError::Call {
                function: "f",
                status: 9
            })
        );
    }

    #[test]
    fn not_supported_is_not_an_error() {
        assert_eq!(check_supported("f", ERROR_NOT_SUPPORTED), Ok(false));
        assert_eq!(check_supported("f", SUCCESS), Ok(true));
        assert!(check_supported("f", 999).is_err());
    }

    #[test]
    fn text_stops_at_the_first_nul() {
        assert_eq!(text("f", b"550.54.14\0junk").as_deref(), Ok("550.54.14"));
        assert_eq!(text("f", b"\0").as_deref(), Ok(""));
    }

    #[test]
    fn text_refuses_a_buffer_without_nul() {
        assert_eq!(text("f", b"abc"), Err(NvmlError::UnterminatedText("f")));
    }

    #[test]
    fn text_replaces_invalid_utf8() {
        assert_eq!(text("f", b"a\xffb\0").as_deref(), Ok("a\u{fffd}b"));
    }

    #[test]
    fn a_missing_library_is_not_installed() {
        let found = Nvml::open(OsStr::new("/nonexistent/hera/libnvidia-ml.so.1"));
        assert!(matches!(found, Ok(None)));
    }
}
