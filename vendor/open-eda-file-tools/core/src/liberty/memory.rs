//! Runtime memory ceiling for one Liberty parse.
//!
//! The monitor reads Linux `VmRSS` from `/proc/self/status`. It is only started
//! when the caller supplies `max_memory_bytes`, so the default path keeps no
//! sampler thread.

use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use super::{ParseLoadError, ParseProgress};

/// Current process resident set size in bytes (Linux `VmRSS`), `None`
/// where it cannot be read.
pub fn current_rss_bytes() -> Option<usize> {
    #[cfg(target_os = "linux")]
    {
        let status = std::fs::read_to_string("/proc/self/status").ok()?;
        for line in status.lines() {
            let Some(rest) = line.strip_prefix("VmRSS:") else {
                continue;
            };
            let mut fields = rest.split_whitespace();
            let value: usize = fields.next()?.parse().ok()?;
            return match fields.next()? {
                "kB" => Some(value.saturating_mul(1024)),
                "mB" => Some(value.saturating_mul(1024 * 1024)),
                _ => None,
            };
        }
        None
    }
    #[cfg(not(target_os = "linux"))]
    {
        None
    }
}

/// Run `work` with a process-RSS ceiling. A background monitor cancels the
/// parse cooperatively once `VmRSS` exceeds `limit`; large allocations are also
/// checked before they are made through `ParseProgress::check_memory_room`.
pub(super) fn parse_with_limit<T>(
    limit: usize,
    progress: &ParseProgress,
    work: impl FnOnce() -> Result<T, ParseLoadError>,
) -> Result<T, ParseLoadError> {
    progress.clear_memory_state();
    let Some(initial) = current_rss_bytes() else {
        return Err(ParseLoadError::Io(std::io::Error::new(
            std::io::ErrorKind::Unsupported,
            "max_memory_bytes requires Linux /proc/self/status",
        )));
    };
    if initial > limit {
        progress.clear_memory_state();
        return Err(ParseLoadError::Memory {
            limit,
            observed: initial,
        });
    }
    progress.set_memory_limit(limit);
    let stop = AtomicBool::new(false);
    let result = std::thread::scope(|scope| {
        let monitor = scope.spawn(|| {
            while !stop.load(Ordering::Relaxed) {
                if let Some(rss) = current_rss_bytes()
                    && rss > limit
                {
                    progress.mark_memory_exceeded(rss);
                    break;
                }
                std::thread::park_timeout(Duration::from_millis(10));
            }
        });
        let result = work();
        stop.store(true, Ordering::Relaxed);
        monitor.thread().unpark();
        let _ = monitor.join();
        result
    });
    let mut exceeded = progress.memory_exceeded_bytes();
    if result.is_ok() && exceeded.is_none() {
        if let Some(rss) = current_rss_bytes()
            && rss > limit
        {
            exceeded = Some(rss);
        }
    }
    progress.clear_memory_state();
    if let Some(observed_now) = exceeded {
        return Err(ParseLoadError::Memory {
            limit,
            observed: initial.max(observed_now),
        });
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[cfg(target_os = "linux")]
    fn monitor_marks_memory_limit_during_work() {
        let Some(initial) = current_rss_bytes() else {
            return;
        };
        let limit = initial + 8 * 1024 * 1024;
        let progress = ParseProgress::default();
        let result: Result<(), ParseLoadError> = parse_with_limit(limit, &progress, || {
            let pressure = vec![1u8; 32 * 1024 * 1024];
            for _ in 0..20 {
                std::thread::sleep(Duration::from_millis(5));
                if progress.memory_exceeded_bytes().is_some() {
                    break;
                }
            }
            std::hint::black_box(&pressure);
            Ok(())
        });
        assert!(matches!(result, Err(ParseLoadError::Memory { .. })));
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn check_memory_room_rejects_projected_allocation() {
        if current_rss_bytes().is_none() {
            return;
        }
        let progress = ParseProgress::default();
        progress.set_memory_limit(1);
        assert!(progress.check_memory_room(4096).is_err());
        assert!(progress.memory_exceeded_bytes().is_some());
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn parse_with_limit_clears_progress_memory_state() {
        if current_rss_bytes().is_none() {
            return;
        }
        let progress = ParseProgress::default();
        let result: Result<(), ParseLoadError> = parse_with_limit(1, &progress, || Ok(()));
        assert!(matches!(result, Err(ParseLoadError::Memory { .. })));
        assert_eq!(progress.memory_exceeded_bytes(), None);
        assert_eq!(progress.memory_limit(), None);
        assert!(progress.check_memory_room(usize::MAX).is_ok());
    }
}
