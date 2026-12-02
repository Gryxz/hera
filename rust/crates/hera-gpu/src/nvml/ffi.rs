//! The raw NVML calls: the only module in `hera-gpu` allowed to use `unsafe` (DR-RUST-2 section 6
//! item 2). Its single caller is the safe wrapper in the parent module.
//!
//! The rules this module keeps, so that every call below is sound:
//!
//! 1. Each function pointer is looked up by NVML's exported name and stored with the C signature
//!    NVML documents for that name (`nvml.h`).
//! 2. [`Api`] owns the [`Library`] the pointers came from, so the code they point to stays mapped
//!    for as long as any pointer can be called.
//! 3. Every pointer handed to NVML comes from a Rust reference or a buffer that lives for the whole
//!    call, together with that buffer's true length.
//! 4. A [`DeviceHandle`] can only be made by [`Api::handle_by_index`], from a successful call.
//! 5. A bare file name (the default `nvml.dll` or `libnvidia-ml.so.1`) is looked for only in the
//!    system's library directories, never in the working directory or on `PATH`, where a copy
//!    could be planted (DR-RUST-2 section 3.3). A path, given with `--nvml-lib`, is opened as given:
//!    whoever passes it vouches that it is NVML or a stand-in for it, such as the tests' stub.
//!
//! Return values are passed up unchanged; the parent module decides what each status means.

use std::ffi::{OsStr, c_char, c_int, c_uint, c_ulonglong, c_void};
use std::path::Path;
use std::ptr;

use libloading::Library;

use super::NvmlError;

/// `nvmlReturn_t`, a C enum: zero is success, anything else is an error code.
pub(super) type Status = c_int;

/// `nvmlDevice_t`: an opaque pointer owned by NVML.
type RawDevice = *mut c_void;

/// Size of the text buffers passed to NVML. NVML's largest documented size for the strings read
/// here is 96 bytes (`NVML_DEVICE_NAME_V2_BUFFER_SIZE`); the driver version needs 80.
pub(super) const TEXT_BUFFER_LEN: usize = 96;

/// A buffer for one NUL-terminated string written by NVML.
pub(super) type TextBuffer = [u8; TEXT_BUFFER_LEN];

/// `TEXT_BUFFER_LEN` as the `unsigned int` NVML expects.
const TEXT_BUFFER_LEN_C: c_uint = 96;
const _: () = assert!(TEXT_BUFFER_LEN_C as usize == TEXT_BUFFER_LEN);

/// `nvmlMemory_t`: total, free and used memory in bytes.
#[repr(C)]
#[derive(Debug, Default, Clone, Copy)]
pub(super) struct RawMemory {
    pub(super) total: c_ulonglong,
    pub(super) free: c_ulonglong,
    pub(super) used: c_ulonglong,
}

/// A GPU handle returned by NVML. Valid while the [`Api`] that made it is loaded and initialised.
#[derive(Debug, Clone, Copy)]
pub(super) struct DeviceHandle(RawDevice);

type InitFn = unsafe extern "C" fn() -> Status;
type ShutdownFn = unsafe extern "C" fn() -> Status;
type DriverVersionFn = unsafe extern "C" fn(*mut c_char, c_uint) -> Status;
type DeviceCountFn = unsafe extern "C" fn(*mut c_uint) -> Status;
type HandleByIndexFn = unsafe extern "C" fn(c_uint, *mut RawDevice) -> Status;
type DeviceNameFn = unsafe extern "C" fn(RawDevice, *mut c_char, c_uint) -> Status;
type MemoryInfoFn = unsafe extern "C" fn(RawDevice, *mut RawMemory) -> Status;

/// The NVML functions `hera-gpu` calls, and the library that holds them.
#[derive(Debug)]
pub(super) struct Api {
    init: InitFn,
    shutdown: ShutdownFn,
    driver_version: DriverVersionFn,
    device_count: DeviceCountFn,
    handle_by_index: HandleByIndexFn,
    device_name: DeviceNameFn,
    memory_info: MemoryInfoFn,
    /// Declared last, so it is dropped (and the library unloaded) after the pointers above.
    _library: Library,
}

/// Looks up `name` in `library` as a function of type `F`.
///
/// # Safety
///
/// `F` must be the C function pointer type that NVML documents for `name`.
unsafe fn function<F: Copy>(library: &Library, name: &'static str) -> Result<F, NvmlError> {
    // SAFETY: the caller guarantees `F` is the signature of `name`. The copied pointer outlives
    // the `Symbol` guard; rule 2 of this module keeps the library loaded while it can be called.
    let symbol = unsafe { library.get::<F>(name) }.map_err(|_| NvmlError::MissingFunction(name))?;
    Ok(*symbol)
}

/// Whether `path` is a bare file name such as `nvml.dll`, with no directory part.
fn is_bare_name(path: &OsStr) -> bool {
    Path::new(path).file_name() == Some(path)
}

/// Opens the library at `path`: a bare file name only from the system's library directories
/// (rule 5), anything else as given. `None` when it cannot be opened.
fn open(path: &OsStr) -> Option<Library> {
    if is_bare_name(path) {
        return open_system(path);
    }
    // SAFETY: opening a library runs its initialisers. `path` came from `--nvml-lib`, whose caller
    // vouches that it is NVML or a stand-in for it whose initialisers are safe to run (rule 5).
    unsafe { Library::new(path) }.ok()
}

/// Opens the system's copy of `name`, looking only in `System32`. Windows would otherwise also
/// search the working directory and every `PATH` entry, which is where a planted `nvml.dll` waits
/// on a machine whose driver installed none.
#[cfg(windows)]
fn open_system(name: &OsStr) -> Option<Library> {
    use libloading::os::windows::{LOAD_LIBRARY_SEARCH_SYSTEM32, Library as WindowsLibrary};
    // SAFETY: opening a library runs its initialisers. The flag limits the search, for `name` and
    // for the libraries it needs, to `System32`, so what opens is the copy the NVIDIA driver
    // installed, written to be loaded by any process.
    unsafe { WindowsLibrary::load_with_flags(name, LOAD_LIBRARY_SEARCH_SYSTEM32) }
        .ok()
        .map(Library::from)
}

/// There is no NVML on macOS, so a bare name is not opened there: `dlopen` would search the
/// working directory for it, and the only copy it could find is a planted one.
#[cfg(target_os = "macos")]
fn open_system(_name: &OsStr) -> Option<Library> {
    None
}

/// Opens the system's copy of `name`. The dynamic loader searches `LD_LIBRARY_PATH`, its cache and
/// the system directories, not the working directory; `capability.py` passes no
/// `LD_LIBRARY_PATH`.
#[cfg(not(any(windows, target_os = "macos")))]
fn open_system(name: &OsStr) -> Option<Library> {
    // SAFETY: opening a library runs its initialisers. A bare name resolves only from the
    // loader's search list above, so what opens is the copy the NVIDIA driver installed, written
    // to be loaded by any process.
    unsafe { Library::new(name) }.ok()
}

impl Api {
    /// Opens the NVML shared library at `path` and looks up every function. A bare file name is
    /// looked for only in the system's library directories (rule 5); a path is opened as given.
    ///
    /// Returns `Ok(None)` when the library cannot be opened: NVML is not installed, or not at that
    /// path. Refuses with [`NvmlError::MissingFunction`] when it opens but lacks a function.
    pub(super) fn load(path: &OsStr) -> Result<Option<Self>, NvmlError> {
        let Some(library) = open(path) else {
            return Ok(None);
        };
        // SAFETY: each type requested below is NVML's documented signature for that name.
        let api = unsafe {
            Self {
                init: function(&library, "nvmlInit_v2")?,
                shutdown: function(&library, "nvmlShutdown")?,
                driver_version: function(&library, "nvmlSystemGetDriverVersion")?,
                device_count: function(&library, "nvmlDeviceGetCount_v2")?,
                handle_by_index: function(&library, "nvmlDeviceGetHandleByIndex_v2")?,
                device_name: function(&library, "nvmlDeviceGetName")?,
                memory_info: function(&library, "nvmlDeviceGetMemoryInfo")?,
                _library: library,
            }
        };
        Ok(Some(api))
    }

    /// `nvmlInit_v2()`.
    pub(super) fn init(&self) -> Status {
        // SAFETY: no arguments; the pointer is valid by rules 1 and 2.
        unsafe { (self.init)() }
    }

    /// `nvmlShutdown()`.
    pub(super) fn shutdown(&self) -> Status {
        // SAFETY: no arguments; the pointer is valid by rules 1 and 2.
        unsafe { (self.shutdown)() }
    }

    /// `nvmlSystemGetDriverVersion(buffer, length)`; on success `buffer` holds the version.
    pub(super) fn driver_version(&self, buffer: &mut TextBuffer) -> Status {
        // SAFETY: `buffer` is a live, writable buffer of exactly `TEXT_BUFFER_LEN_C` bytes.
        unsafe { (self.driver_version)(buffer.as_mut_ptr().cast(), TEXT_BUFFER_LEN_C) }
    }

    /// `nvmlDeviceGetCount_v2(&count)`.
    pub(super) fn device_count(&self, count: &mut c_uint) -> Status {
        // SAFETY: `count` is a live, writable `unsigned int`.
        unsafe { (self.device_count)(count) }
    }

    /// `nvmlDeviceGetHandleByIndex_v2(index, &handle)`; the handle only on success.
    pub(super) fn handle_by_index(&self, index: c_uint) -> Result<DeviceHandle, Status> {
        let mut raw: RawDevice = ptr::null_mut();
        // SAFETY: `raw` is a live, writable `nvmlDevice_t`.
        let status = unsafe { (self.handle_by_index)(index, &raw mut raw) };
        if status == 0 {
            Ok(DeviceHandle(raw))
        } else {
            Err(status)
        }
    }

    /// `nvmlDeviceGetName(device, buffer, length)`; on success `buffer` holds the name.
    pub(super) fn device_name(&self, device: DeviceHandle, buffer: &mut TextBuffer) -> Status {
        // SAFETY: `device` came from a successful `handle_by_index` (rule 4); `buffer` is a live,
        // writable buffer of exactly `TEXT_BUFFER_LEN_C` bytes.
        unsafe { (self.device_name)(device.0, buffer.as_mut_ptr().cast(), TEXT_BUFFER_LEN_C) }
    }

    /// `nvmlDeviceGetMemoryInfo(device, &memory)`.
    pub(super) fn memory_info(&self, device: DeviceHandle, memory: &mut RawMemory) -> Status {
        // SAFETY: `device` came from a successful `handle_by_index` (rule 4); `memory` is a live,
        // writable `nvmlMemory_t` with NVML's layout (`repr(C)`, three `unsigned long long`).
        unsafe { (self.memory_info)(device.0, memory) }
    }
}

#[cfg(test)]
mod tests {
    use std::env::consts::{DLL_PREFIX, DLL_SUFFIX};
    use std::path::PathBuf;

    use super::*;

    /// `hera-nvml-stub`, built beside this test binary because it is a dev-dependency. It answers
    /// with two GPUs while `HERA_NVML_STUB_SCRIPT` is unset.
    fn stub_path() -> PathBuf {
        let exe = std::env::current_exe().unwrap();
        exe.parent()
            .unwrap()
            .join(format!("{DLL_PREFIX}hera_nvml_stub{DLL_SUFFIX}"))
    }

    #[test]
    fn only_a_name_without_a_directory_is_bare() {
        assert!(is_bare_name(OsStr::new("nvml.dll")));
        assert!(is_bare_name(OsStr::new("libnvidia-ml.so.1")));
        for path in [
            "/usr/lib/x86_64-linux-gnu/libnvidia-ml.so.1",
            "./libnvidia-ml.so.1",
            "lib/libnvidia-ml.so.1",
            "..",
            "",
        ] {
            assert!(!is_bare_name(OsStr::new(path)), "{path:?}");
        }
    }

    #[cfg(windows)]
    #[test]
    fn windows_paths_are_not_bare() {
        for path in [r"C:\Windows\System32\nvml.dll", r".\nvml.dll", "C:nvml.dll"] {
            assert!(!is_bare_name(OsStr::new(path)), "{path:?}");
        }
    }

    #[test]
    fn an_index_nvml_refuses_gives_its_status_and_no_handle() {
        let api = Api::load(stub_path().as_os_str()).unwrap().unwrap();
        assert_eq!(api.init(), 0);
        // NVML_ERROR_INVALID_ARGUMENT: the stub has GPUs 0 and 1 only.
        assert_eq!(api.handle_by_index(2).unwrap_err(), 2);
        assert_eq!(api.shutdown(), 0);
    }
}
