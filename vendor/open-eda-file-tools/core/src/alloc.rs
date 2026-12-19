//! Returning freed heap memory to the operating system.
//!
//! glibc keeps memory freed by small and medium allocations inside its
//! arenas. After a large parse, that can leave gigabytes resident (measured:
//! 1.31 GB after dropping a 1.4 GB Liberty document, 15 MB after a trim),
//! which counts against process-RSS limits such as `max_memory_bytes` and
//! cgroup accounting. A trim takes milliseconds to tens of milliseconds.

/// Inputs at least this large trim the heap when their parse ends, and
/// documents of at least this much source trim it when dropped.
#[doc(hidden)]
pub const RELEASE_AFTER_INPUT_BYTES: u64 = 4 * 1024 * 1024;

/// Return freed heap memory to the operating system (glibc `malloc_trim`).
///
/// Returns `true` when memory was released. On platforms without
/// `malloc_trim` this does nothing and returns `false`.
pub fn release_free_memory() -> bool {
    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    {
        unsafe extern "C" {
            fn malloc_trim(pad: usize) -> std::ffi::c_int;
        }
        // SAFETY: malloc_trim only walks glibc's own arenas.
        unsafe { malloc_trim(0) != 0 }
    }
    #[cfg(not(all(target_os = "linux", target_env = "gnu")))]
    {
        false
    }
}
