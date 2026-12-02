//! The exported C functions, with the names and signatures of the NVML API.
//!
//! This is the only module of the crate allowed to use `unsafe`. Each function checks its
//! pointers for null, turns them into a reference or a slice, and hands over to the safe logic
//! in `script`. A device handle is not a real pointer: its address is the GPU index plus one,
//! and it is never dereferenced.

// The names are NVML's C symbol names; the C library that `hera-gpu` loads must export them.
#![allow(non_snake_case)]

use std::ffi::{c_char, c_int, c_uint, c_ulonglong, c_void};
use std::{ptr, slice};

use crate::script::{self, ERROR_INVALID_ARGUMENT, SUCCESS};

/// `nvmlMemory_t`: total, free and used memory in bytes.
#[repr(C)]
#[derive(Debug)]
pub struct NvmlMemory {
    /// Total memory, bytes.
    pub total: c_ulonglong,
    /// Free memory, bytes.
    pub free: c_ulonglong,
    /// Used memory, bytes.
    pub used: c_ulonglong,
}

/// Turns a caller's text buffer into a byte slice; `None` for a null pointer or a size that does
/// not fit in `usize`.
///
/// # Safety
///
/// `buffer` must be null or point to `length` writable bytes that nothing else uses while the
/// returned slice lives.
unsafe fn text_buffer<'a>(buffer: *mut c_char, length: c_uint) -> Option<&'a mut [u8]> {
    let length = usize::try_from(length).ok()?;
    if buffer.is_null() {
        return None;
    }
    // SAFETY: `buffer` is not null, and the caller guarantees it points to `length` writable
    // bytes used by no one else; `u8` and `c_char` have the same size and alignment.
    Some(unsafe { slice::from_raw_parts_mut(buffer.cast::<u8>(), length) })
}

/// The GPU index a handle made by [`nvmlDeviceGetHandleByIndex_v2`] stands for.
fn handle_index(device: *mut c_void) -> Option<usize> {
    device.addr().checked_sub(1)
}

/// `nvmlInit_v2`: succeeds unless the script is `init-error` (or unknown).
#[unsafe(no_mangle)]
pub extern "C" fn nvmlInit_v2() -> c_int {
    script::init()
}

/// `nvmlShutdown`: undoes one successful `nvmlInit_v2`.
#[unsafe(no_mangle)]
pub extern "C" fn nvmlShutdown() -> c_int {
    script::shutdown()
}

/// `nvmlSystemGetDriverVersion`: writes the driver version and a NUL into `version`.
///
/// # Safety
///
/// `version` must be null or point to `length` writable bytes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvmlSystemGetDriverVersion(version: *mut c_char, length: c_uint) -> c_int {
    // SAFETY: the caller guarantees `version` is null or points to `length` writable bytes.
    match unsafe { text_buffer(version, length) } {
        Some(out) => script::driver_version(out),
        None => ERROR_INVALID_ARGUMENT,
    }
}

/// `nvmlDeviceGetCount_v2`: writes the number of scripted GPUs into `count`.
///
/// # Safety
///
/// `count` must be null or point to a writable `unsigned int`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvmlDeviceGetCount_v2(count: *mut c_uint) -> c_int {
    // SAFETY: the caller guarantees `count` is null or valid for writes; `as_mut` handles null.
    match unsafe { count.as_mut() } {
        Some(out) => script::device_count(out),
        None => ERROR_INVALID_ARGUMENT,
    }
}

/// `nvmlDeviceGetHandleByIndex_v2`: writes the handle of GPU `index` into `device`.
///
/// # Safety
///
/// `device` must be null or point to a writable `nvmlDevice_t`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvmlDeviceGetHandleByIndex_v2(
    index: c_uint,
    device: *mut *mut c_void,
) -> c_int {
    // SAFETY: the caller guarantees `device` is null or valid for writes; `as_mut` handles null.
    let Some(out) = (unsafe { device.as_mut() }) else {
        return ERROR_INVALID_ARGUMENT;
    };
    let Ok(index) = usize::try_from(index) else {
        return ERROR_INVALID_ARGUMENT;
    };
    if let Err(status) = script::gpu(index) {
        return status;
    }
    match index.checked_add(1) {
        Some(address) => {
            *out = ptr::without_provenance_mut(address);
            SUCCESS
        }
        None => ERROR_INVALID_ARGUMENT,
    }
}

/// `nvmlDeviceGetName`: writes the GPU's name and a NUL into `name`, or reports it as not
/// supported when the script says so.
///
/// # Safety
///
/// `name` must be null or point to `length` writable bytes.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvmlDeviceGetName(
    device: *mut c_void,
    name: *mut c_char,
    length: c_uint,
) -> c_int {
    let Some(index) = handle_index(device) else {
        return ERROR_INVALID_ARGUMENT;
    };
    // SAFETY: the caller guarantees `name` is null or points to `length` writable bytes.
    let Some(out) = (unsafe { text_buffer(name, length) }) else {
        return ERROR_INVALID_ARGUMENT;
    };
    match script::gpu(index) {
        Ok(gpu) => match gpu.name {
            Some(text) => script::copy_text(text, out),
            None => script::ERROR_NOT_SUPPORTED,
        },
        Err(status) => status,
    }
}

/// `nvmlDeviceGetMemoryInfo`: writes the GPU's memory figures into `memory`, or reports them as
/// not supported when the script says so.
///
/// # Safety
///
/// `memory` must be null or point to a writable `nvmlMemory_t`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn nvmlDeviceGetMemoryInfo(
    device: *mut c_void,
    memory: *mut NvmlMemory,
) -> c_int {
    let Some(index) = handle_index(device) else {
        return ERROR_INVALID_ARGUMENT;
    };
    // SAFETY: the caller guarantees `memory` is null or valid for writes; `as_mut` handles null.
    let Some(out) = (unsafe { memory.as_mut() }) else {
        return ERROR_INVALID_ARGUMENT;
    };
    match script::gpu(index) {
        Ok(gpu) => match gpu.memory {
            Some(m) => {
                *out = NvmlMemory {
                    total: m.total,
                    free: m.free,
                    used: m.used,
                };
                SUCCESS
            }
            None => script::ERROR_NOT_SUPPORTED,
        },
        Err(status) => status,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::script::{ERROR_INSUFFICIENT_SIZE, SCRIPT_ENV};

    /// The size of the text buffers `hera-gpu` passes.
    const LEN: c_uint = 96;

    /// The handle `nvmlDeviceGetHandleByIndex_v2` gives GPU `index`, made without calling it, so
    /// the checks that come before the script can be reached uninitialised.
    fn handle_of(index: usize) -> *mut c_void {
        ptr::without_provenance_mut(index + 1)
    }

    /// Runs `test` between `nvmlInit_v2` and `nvmlShutdown`, under the default script (two GPUs).
    fn initialised(test: impl FnOnce()) {
        assert!(
            std::env::var_os(SCRIPT_ENV).is_none(),
            "unset {SCRIPT_ENV} to run these tests"
        );
        assert_eq!(nvmlInit_v2(), SUCCESS);
        test();
        assert_eq!(nvmlShutdown(), SUCCESS);
    }

    /// `nvmlDeviceGetHandleByIndex_v2(index)`: the status and the handle written.
    fn handle_by_index(index: c_uint) -> (c_int, *mut c_void) {
        let mut device = ptr::null_mut();
        // SAFETY: `device` is a live, writable `nvmlDevice_t`.
        let status = unsafe { nvmlDeviceGetHandleByIndex_v2(index, &raw mut device) };
        (status, device)
    }

    #[test]
    fn null_pointers_are_invalid_arguments() {
        // SAFETY: every pointer is null, which each function must refuse without writing.
        unsafe {
            assert_eq!(
                nvmlSystemGetDriverVersion(ptr::null_mut(), LEN),
                ERROR_INVALID_ARGUMENT
            );
            assert_eq!(
                nvmlDeviceGetCount_v2(ptr::null_mut()),
                ERROR_INVALID_ARGUMENT
            );
            assert_eq!(
                nvmlDeviceGetHandleByIndex_v2(0, ptr::null_mut()),
                ERROR_INVALID_ARGUMENT
            );
            assert_eq!(
                nvmlDeviceGetName(handle_of(0), ptr::null_mut(), LEN),
                ERROR_INVALID_ARGUMENT
            );
            assert_eq!(
                nvmlDeviceGetMemoryInfo(handle_of(0), ptr::null_mut()),
                ERROR_INVALID_ARGUMENT
            );
        }
    }

    #[test]
    fn the_null_handle_is_an_invalid_argument_not_gpu_0() {
        let mut name = [0_u8; 96];
        let mut memory = NvmlMemory {
            total: 1,
            free: 1,
            used: 1,
        };
        // SAFETY: `name` holds `LEN` writable bytes and `memory` is a live `nvmlMemory_t`.
        unsafe {
            assert_eq!(
                nvmlDeviceGetName(ptr::null_mut(), name.as_mut_ptr().cast(), LEN),
                ERROR_INVALID_ARGUMENT
            );
            assert_eq!(
                nvmlDeviceGetMemoryInfo(ptr::null_mut(), &raw mut memory),
                ERROR_INVALID_ARGUMENT
            );
        }
        assert_eq!(name, [0; 96]);
        assert_eq!((memory.total, memory.free, memory.used), (1, 1, 1));
    }

    #[test]
    fn an_index_or_handle_past_the_last_gpu_is_an_invalid_argument() {
        initialised(|| {
            assert_eq!(
                handle_by_index(2),
                (ERROR_INVALID_ARGUMENT, ptr::null_mut())
            );
            let mut name = [0_u8; 96];
            let mut memory = NvmlMemory {
                total: 0,
                free: 0,
                used: 0,
            };
            // SAFETY: `name` holds `LEN` writable bytes and `memory` is a live `nvmlMemory_t`.
            unsafe {
                assert_eq!(
                    nvmlDeviceGetName(handle_of(2), name.as_mut_ptr().cast(), LEN),
                    ERROR_INVALID_ARGUMENT
                );
                assert_eq!(
                    nvmlDeviceGetMemoryInfo(handle_of(2), &raw mut memory),
                    ERROR_INVALID_ARGUMENT
                );
            }
        });
    }

    #[test]
    fn a_buffer_without_room_for_the_text_and_nul_is_insufficient_size() {
        initialised(|| {
            let mut text = [0_u8; 96];
            let (status, gpu0) = handle_by_index(0);
            assert_eq!(status, SUCCESS);
            // "550.54.14" is 9 bytes, so a length of 9 leaves no room for the NUL.
            for length in [0, 9] {
                // SAFETY: `text` holds 96 writable bytes, more than `length`.
                unsafe {
                    assert_eq!(
                        nvmlSystemGetDriverVersion(text.as_mut_ptr().cast(), length),
                        ERROR_INSUFFICIENT_SIZE
                    );
                    assert_eq!(
                        nvmlDeviceGetName(gpu0, text.as_mut_ptr().cast(), length),
                        ERROR_INSUFFICIENT_SIZE
                    );
                }
            }
            assert_eq!(text, [0; 96]);
        });
    }

    #[test]
    fn valid_calls_answer_from_the_script() {
        initialised(|| {
            let mut count = 0;
            // SAFETY: `count` is a live, writable `unsigned int`.
            assert_eq!(unsafe { nvmlDeviceGetCount_v2(&raw mut count) }, SUCCESS);
            assert_eq!(count, 2);
            let (status, gpu1) = handle_by_index(1);
            assert_eq!((status, gpu1.addr()), (SUCCESS, 2));
            let mut text = [0xAA_u8; 96];
            let mut memory = NvmlMemory {
                total: 0,
                free: 0,
                used: 0,
            };
            // SAFETY: `text` holds `LEN` writable bytes and `memory` is a live `nvmlMemory_t`.
            unsafe {
                assert_eq!(
                    nvmlDeviceGetName(gpu1, text.as_mut_ptr().cast(), LEN),
                    SUCCESS
                );
                assert_eq!(nvmlDeviceGetMemoryInfo(gpu1, &raw mut memory), SUCCESS);
            }
            assert_eq!(text.get(..24), Some(&b"NVIDIA GeForce RTX 3060\0"[..]));
            assert_eq!(memory.total, 12_288 * 1024 * 1024);
        });
    }
}
