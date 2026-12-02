//! The scripted answers, and the safe logic behind every exported function.
//!
//! Nothing here touches a raw pointer: [`crate::exports`] turns the caller's pointers into
//! references and slices, then calls these functions.

use std::env;
use std::ffi::c_int;
use std::sync::atomic::{AtomicU32, Ordering};

/// The environment variable that picks the script. Read on every call, so a test sets it once
/// for the process it starts.
pub const SCRIPT_ENV: &str = "HERA_NVML_STUB_SCRIPT";

/// `NVML_SUCCESS`.
pub(crate) const SUCCESS: c_int = 0;
/// `NVML_ERROR_UNINITIALIZED`: a call before `nvmlInit_v2` or after the last `nvmlShutdown`.
pub(crate) const ERROR_UNINITIALIZED: c_int = 1;
/// `NVML_ERROR_INVALID_ARGUMENT`: a null pointer or an index past the last GPU.
pub(crate) const ERROR_INVALID_ARGUMENT: c_int = 2;
/// `NVML_ERROR_NOT_SUPPORTED`: the field is not available on this GPU.
pub(crate) const ERROR_NOT_SUPPORTED: c_int = 3;
/// `NVML_ERROR_INSUFFICIENT_SIZE`: the caller's text buffer is too small.
pub(crate) const ERROR_INSUFFICIENT_SIZE: c_int = 7;
/// `NVML_ERROR_DRIVER_NOT_LOADED`.
pub(crate) const ERROR_DRIVER_NOT_LOADED: c_int = 9;
/// `NVML_ERROR_UNKNOWN`.
pub(crate) const ERROR_UNKNOWN: c_int = 999;

const MIB: u64 = 1024 * 1024;

/// The driver version every working script reports.
const DRIVER_VERSION: &str = "550.54.14";

/// Memory figures in bytes, as `nvmlMemory_t` carries them.
#[derive(Debug, Clone, Copy)]
pub(crate) struct FakeMemory {
    pub(crate) total: u64,
    pub(crate) free: u64,
    pub(crate) used: u64,
}

/// One scripted GPU. `name` or `memory` is `None` when the script reports it as not supported.
#[derive(Debug, Clone, Copy)]
pub(crate) struct FakeGpu {
    pub(crate) name: Option<&'static str>,
    pub(crate) memory: Option<FakeMemory>,
}

/// The first GPU. Its total is 123 bytes over a whole MiB, which `nvidia-smi` would print as
/// 24564, so the Python side's rounding to whole MiB is exercised end to end.
const RTX_4090: FakeGpu = FakeGpu {
    name: Some("NVIDIA GeForce RTX 4090"),
    memory: Some(FakeMemory {
        total: 24_564 * MIB + 123,
        free: 23_010 * MIB,
        used: 1_554 * MIB + 123,
    }),
};

const RTX_3060: FakeGpu = FakeGpu {
    name: Some("NVIDIA GeForce RTX 3060"),
    memory: Some(FakeMemory {
        total: 12_288 * MIB,
        free: 11_000 * MIB,
        used: 1_288 * MIB,
    }),
};

const RTX_3060_NO_MEMORY: FakeGpu = FakeGpu {
    name: RTX_3060.name,
    memory: None,
};

const RTX_4090_NO_NAME: FakeGpu = FakeGpu {
    name: None,
    memory: RTX_4090.memory,
};

/// Which answers the library gives.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Script {
    TwoGpus,
    ZeroGpus,
    InitError,
    FieldNotAvailable,
    NameNotAvailable,
    /// The variable holds a name this stub does not know.
    Unknown,
}

impl Script {
    /// The script named by [`SCRIPT_ENV`]; [`Script::TwoGpus`] when the variable is unset.
    pub(crate) fn current() -> Self {
        match env::var(SCRIPT_ENV) {
            Err(env::VarError::NotPresent) => Self::TwoGpus,
            Err(env::VarError::NotUnicode(_)) => Self::Unknown,
            Ok(name) => Self::from_name(&name),
        }
    }

    fn from_name(name: &str) -> Self {
        match name {
            "two-gpus" => Self::TwoGpus,
            "zero-gpus" => Self::ZeroGpus,
            "init-error" => Self::InitError,
            "field-not-available" => Self::FieldNotAvailable,
            "name-not-available" => Self::NameNotAvailable,
            _ => Self::Unknown,
        }
    }

    fn gpus(self) -> &'static [FakeGpu] {
        match self {
            Self::TwoGpus => &[RTX_4090, RTX_3060],
            Self::FieldNotAvailable => &[RTX_4090, RTX_3060_NO_MEMORY],
            Self::NameNotAvailable => &[RTX_4090_NO_NAME],
            Self::ZeroGpus | Self::InitError | Self::Unknown => &[],
        }
    }
}

/// How many `nvmlInit_v2` calls have not yet been matched by `nvmlShutdown`, as in NVML.
static INIT_COUNT: AtomicU32 = AtomicU32::new(0);

fn initialised() -> bool {
    INIT_COUNT.load(Ordering::SeqCst) > 0
}

/// `nvmlInit_v2`.
pub(crate) fn init() -> c_int {
    match Script::current() {
        Script::InitError => ERROR_DRIVER_NOT_LOADED,
        Script::Unknown => ERROR_UNKNOWN,
        Script::TwoGpus
        | Script::ZeroGpus
        | Script::FieldNotAvailable
        | Script::NameNotAvailable => {
            INIT_COUNT.fetch_add(1, Ordering::SeqCst);
            SUCCESS
        }
    }
}

/// `nvmlShutdown`.
pub(crate) fn shutdown() -> c_int {
    let previous = INIT_COUNT.fetch_update(Ordering::SeqCst, Ordering::SeqCst, |count| {
        count.checked_sub(1)
    });
    match previous {
        Ok(_) => SUCCESS,
        Err(_) => ERROR_UNINITIALIZED,
    }
}

/// `nvmlSystemGetDriverVersion`, writing into `out`.
pub(crate) fn driver_version(out: &mut [u8]) -> c_int {
    if !initialised() {
        return ERROR_UNINITIALIZED;
    }
    if Script::current() == Script::FieldNotAvailable {
        return ERROR_NOT_SUPPORTED;
    }
    copy_text(DRIVER_VERSION, out)
}

/// `nvmlDeviceGetCount_v2`.
pub(crate) fn device_count(count: &mut u32) -> c_int {
    if !initialised() {
        return ERROR_UNINITIALIZED;
    }
    match u32::try_from(Script::current().gpus().len()) {
        Ok(n) => {
            *count = n;
            SUCCESS
        }
        Err(_) => ERROR_UNKNOWN,
    }
}

/// The scripted GPU at `index`, or the NVML status to return instead.
pub(crate) fn gpu(index: usize) -> Result<FakeGpu, c_int> {
    if !initialised() {
        return Err(ERROR_UNINITIALIZED);
    }
    Script::current()
        .gpus()
        .get(index)
        .copied()
        .ok_or(ERROR_INVALID_ARGUMENT)
}

/// Copies `text` and a terminating NUL into `out`, as NVML's text functions do.
/// Refuses with `NVML_ERROR_INSUFFICIENT_SIZE` when `out` cannot hold both.
pub(crate) fn copy_text(text: &str, out: &mut [u8]) -> c_int {
    let bytes = text.as_bytes();
    let Some(slot) = out.get_mut(..=bytes.len()) else {
        return ERROR_INSUFFICIENT_SIZE;
    };
    let (head, nul) = slot.split_at_mut(bytes.len());
    head.copy_from_slice(bytes);
    nul.fill(0);
    SUCCESS
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn copy_text_writes_a_terminating_nul() {
        let mut out = [0xAA_u8; 6];
        assert_eq!(copy_text("abc", &mut out), SUCCESS);
        assert_eq!(&out, b"abc\0\xAA\xAA");
    }

    #[test]
    fn copy_text_refuses_a_buffer_without_room_for_the_nul() {
        let mut out = [0_u8; 3];
        assert_eq!(copy_text("abc", &mut out), ERROR_INSUFFICIENT_SIZE);
        assert_eq!(out, [0, 0, 0]);
    }

    #[test]
    fn script_names() {
        assert_eq!(Script::from_name("two-gpus"), Script::TwoGpus);
        assert_eq!(Script::from_name("zero-gpus"), Script::ZeroGpus);
        assert_eq!(Script::from_name("init-error"), Script::InitError);
        assert_eq!(
            Script::from_name("field-not-available"),
            Script::FieldNotAvailable
        );
        assert_eq!(Script::from_name("two_gpus"), Script::Unknown);
    }

    #[test]
    fn field_not_available_hides_only_the_second_memory() {
        let gpus = Script::FieldNotAvailable.gpus();
        assert!(gpus[0].memory.is_some());
        assert!(gpus[1].memory.is_none());
        assert_eq!(gpus[1].name, RTX_3060.name);
    }

    #[test]
    fn name_not_available_hides_only_the_name() {
        assert_eq!(
            Script::from_name("name-not-available"),
            Script::NameNotAvailable
        );
        let gpus = Script::NameNotAvailable.gpus();
        assert_eq!(gpus.len(), 1);
        assert!(gpus[0].name.is_none());
        assert_eq!(
            gpus[0].memory.map(|m| m.total),
            RTX_4090.memory.map(|m| m.total)
        );
    }
}
