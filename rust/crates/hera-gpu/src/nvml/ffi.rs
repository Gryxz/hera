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
//!
//! Return values are passed up unchanged; the parent module decides what each status means.

use std::ffi::{OsStr, c_char, c_int, c_uint, c_ulonglong, c_void};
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

impl Api {
    /// Opens the NVML shared library at `path` (a file name or a path) and looks up every function.
    ///
    /// Returns `Ok(None)` when the library cannot be opened: NVML is not installed, or not at that
    /// path. Refuses with [`NvmlError::MissingFunction`] when it opens but lacks a function.
    pub(super) fn load(path: &OsStr) -> Result<Option<Self>, NvmlError> {
        // SAFETY: opening a library runs its initialisers. The library opened here is NVML (or
        // the test stub standing in for it), whose initialisers are written to be loaded by any
        // process; nothing else is loaded.
        let Ok(library) = (unsafe { Library::new(path) }) else {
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
