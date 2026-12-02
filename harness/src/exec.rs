//! Run candidate machine code in a forked child process.
//!
//! The parent maps the code executable and preallocates a shared result
//! buffer, then forks. The child only calls into the trampoline and writes
//! results into shared memory (no allocation after fork, so this is safe in a
//! multithreaded host process). A crash, illegal instruction or hang kills
//! only the child; the parent reports it.
//!
//! Functions that take pointers get an arena: memory the child maps at
//! `ARENA_BASE`, loaded with one image per input before the call and copied
//! back out after it. The address is fixed so pointer arguments, and pointers
//! a function returns, are the same values for the reference and a
//! candidate. Guard pages (no access) after buffers make a read past the end
//! crash instead of quietly passing. The arena is mapped in the child, after
//! the fork: several host threads may run the harness at once, and fixed
//! mappings in the parent would collide.

use std::num::NonZeroUsize;
use std::ptr::NonNull;
use std::time::{Duration, Instant};

use memmap2::{Mmap, MmapMut};
use nix::errno::Errno;
use nix::sched::{CpuSet, sched_setaffinity};
use nix::sys::mman::{MapFlags, ProtFlags, mmap_anonymous, mprotect, munmap};
use nix::sys::resource::{Resource, setrlimit};
use nix::sys::signal::{SigHandler, Signal, kill, signal};
use nix::sys::wait::{WaitPidFlag, WaitStatus, waitpid};
use nix::unistd::{ForkResult, Pid, fork};

use crate::trampoline::{Args, CallOut, oqed_call, oqed_time};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Ok,
    Crashed,
    TimedOut,
}

#[derive(Debug)]
pub struct ExecOutcome {
    pub status: Status,
    /// Signal that killed the child, if it crashed.
    pub signal: Option<i32>,
    /// Number of inputs that ran to completion; on a crash, the index of the
    /// input that crashed.
    pub completed: usize,
    pub outputs: Vec<CallOut>,
    /// The arena after each completed call, `Arena::len` bytes each (guard
    /// pages read as zeros). Empty without an arena.
    pub memory: Vec<u8>,
}

#[derive(Debug)]
pub struct BenchOutcome {
    pub status: Status,
    pub signal: Option<i32>,
    /// TSC ticks per call, one entry per repetition (after warmup).
    pub samples: Vec<f64>,
}

#[derive(Debug, Clone, Copy)]
pub enum Error {
    EmptyCode,
    NoInputs,
    /// Images don't match the arena's size or the number of inputs.
    BadArena,
    Sys(nix::Error),
    Io,
}

impl From<nix::Error> for Error {
    fn from(e: nix::Error) -> Self {
        Error::Sys(e)
    }
}

pub const PAGE: usize = 4096;
/// Where the arena is mapped in the child. Far from the heap, the program
/// and the mmap area, and canonical.
pub const ARENA_BASE: usize = 0x6000_0000_0000;

/// Memory for pointer arguments.
pub struct Arena<'a> {
    /// Per page: true for a guard page (no access).
    pub guard: Vec<bool>,
    /// The arena's contents before each call: one `len()`-byte image per
    /// input for `execute`, a single image for `bench`. Guard pages' bytes
    /// are ignored.
    pub images: &'a [u8],
}

impl Arena<'_> {
    pub fn len(&self) -> usize {
        self.guard.len() * PAGE
    }

    fn check(&self, images: usize) -> Result<(), Error> {
        if self.guard.is_empty() || self.images.len() != images * self.len() {
            return Err(Error::BadArena);
        }
        Ok(())
    }

    /// Map the arena at `ARENA_BASE` and protect its guard pages. Runs in
    /// the child; returns the errno on failure.
    fn map(&self) -> Result<*mut u8, Errno> {
        // SAFETY: MAP_FIXED_NOREPLACE never replaces an existing mapping.
        let p = unsafe {
            mmap_anonymous(
                NonZeroUsize::new(ARENA_BASE),
                NonZeroUsize::new(self.len()).unwrap(),
                ProtFlags::PROT_READ | ProtFlags::PROT_WRITE,
                MapFlags::MAP_PRIVATE | MapFlags::MAP_FIXED_NOREPLACE,
            )?
        };
        // Kernels before 4.17 take the address only as a hint.
        if p.as_ptr() as usize != ARENA_BASE {
            return Err(Errno::EEXIST);
        }
        for (i, _) in self.guard.iter().enumerate().filter(|(_, g)| **g) {
            // SAFETY: the page lies inside the mapping made above.
            unsafe { mprotect(p.byte_add(i * PAGE), PAGE, ProtFlags::PROT_NONE)? };
        }
        Ok(p.as_ptr().cast())
    }

    /// Copy the accessible pages from `src` to `dst` (one of them the arena).
    ///
    /// SAFETY: both point to `len()` bytes; the arena's guard pages are skipped.
    unsafe fn copy(&self, src: *const u8, dst: *mut u8) {
        for (i, _) in self.guard.iter().enumerate().filter(|(_, g)| !**g) {
            unsafe { std::ptr::copy_nonoverlapping(src.add(i * PAGE), dst.add(i * PAGE), PAGE) };
        }
    }
}

/// Executable copy of the candidate code.
fn map_code(code: &[u8]) -> Result<Mmap, Error> {
    if code.is_empty() {
        return Err(Error::EmptyCode);
    }
    let mut m = MmapMut::map_anon(code.len()).map_err(|_| Error::Io)?;
    m.copy_from_slice(code);
    m.make_exec().map_err(|_| Error::Io)
}

/// Anonymous memory shared between parent and child.
struct Shared {
    ptr: NonNull<u8>,
    len: usize,
}

impl Shared {
    fn new(len: usize) -> Result<Self, Error> {
        let len = len.max(8);
        // SAFETY: fresh anonymous mapping, no existing memory is aliased.
        let ptr = unsafe {
            mmap_anonymous(
                None,
                NonZeroUsize::new(len).unwrap(),
                ProtFlags::PROT_READ | ProtFlags::PROT_WRITE,
                MapFlags::MAP_SHARED,
            )?
        };
        Ok(Shared {
            ptr: ptr.cast(),
            len,
        })
    }

    fn as_mut<T>(&self) -> *mut T {
        self.ptr.as_ptr().cast()
    }
}

impl Drop for Shared {
    fn drop(&mut self) {
        // SAFETY: we own the mapping and nothing borrows it past this point.
        unsafe {
            let _ = munmap(self.ptr.cast(), self.len);
        }
    }
}

/// Fork, run `child` in the child, and wait up to `timeout`.
fn run_in_child(timeout: Duration, child: impl FnOnce()) -> Result<(Status, Option<i32>), Error> {
    // SAFETY: the child only runs `child` (which must not allocate) and exits.
    match unsafe { fork()? } {
        ForkResult::Child => {
            prepare_child();
            child();
            // SAFETY: `_exit` skips atexit handlers inherited from the host process.
            unsafe { libc::_exit(0) }
        }
        ForkResult::Parent { child } => wait_child(child, timeout),
    }
}

/// Restore default fault handling (the host may have installed handlers,
/// e.g. Python's faulthandler) and disable core dumps.
fn prepare_child() {
    for sig in [
        Signal::SIGSEGV,
        Signal::SIGBUS,
        Signal::SIGILL,
        Signal::SIGFPE,
        Signal::SIGTRAP,
    ] {
        // SAFETY: resetting to the default action installs no handler code.
        unsafe {
            let _ = signal(sig, SigHandler::SigDfl);
        }
    }
    let _ = setrlimit(Resource::RLIMIT_CORE, 0, 0);
}

fn wait_child(pid: Pid, timeout: Duration) -> Result<(Status, Option<i32>), Error> {
    let deadline = Instant::now() + timeout;
    loop {
        match waitpid(pid, Some(WaitPidFlag::WNOHANG))? {
            WaitStatus::StillAlive => {
                if Instant::now() >= deadline {
                    let _ = kill(pid, Signal::SIGKILL);
                    let _ = waitpid(pid, None);
                    return Ok((Status::TimedOut, None));
                }
                std::thread::sleep(Duration::from_micros(100));
            }
            WaitStatus::Exited(_, 0) => return Ok((Status::Ok, None)),
            WaitStatus::Exited(_, _) => return Ok((Status::Crashed, None)),
            WaitStatus::Signaled(_, sig, _) => return Ok((Status::Crashed, Some(sig as i32))),
            _ => continue,
        }
    }
}

/// Call `code` once per argument tuple, with the arena (if any) loaded with
/// that input's image.
pub fn execute(
    code: &[u8],
    inputs: &[Args],
    arena: Option<&Arena>,
    timeout: Duration,
) -> Result<ExecOutcome, Error> {
    if let Some(a) = arena {
        a.check(inputs.len())?;
    }
    let code = map_code(code)?;
    let alen = arena.map_or(0, Arena::len);
    // Layout: [completed: u64][arena errno: u64][CallOut; n][arena image; n]
    let n = inputs.len();
    let shared = Shared::new(16 + n * (size_of::<CallOut>() + alen))?;
    let completed: *mut u64 = shared.as_mut();
    // SAFETY: all offsets below stay inside the layout above.
    let errno: *mut u64 = unsafe { completed.add(1) };
    let outs: *mut CallOut = unsafe { shared.as_mut::<u8>().add(16).cast() };
    let mem: *mut u8 = unsafe { outs.add(n).cast() };

    let (status, signal) = run_in_child(timeout, || {
        let base = match arena.map(Arena::map).transpose() {
            Ok(b) => b,
            Err(e) => {
                // SAFETY: the header is in the shared buffer.
                unsafe { errno.write_volatile(e as u64) };
                return;
            }
        };
        for (i, args) in inputs.iter().enumerate() {
            // SAFETY: `code` is mapped executable; the trampoline checks the ABI
            // contract, and any fault only kills this child. Images and the
            // arena are `alen` bytes each.
            unsafe {
                if let (Some(a), Some(b)) = (arena, base) {
                    a.copy(a.images.as_ptr().add(i * alen), b);
                }
                oqed_call(code.as_ptr(), args, outs.add(i));
                if let (Some(a), Some(b)) = (arena, base) {
                    a.copy(b, mem.add(i * alen));
                }
                completed.write_volatile(i as u64 + 1);
            }
        }
    })?;

    // SAFETY: the child has exited; the parent is the only user of `shared`.
    unsafe {
        if let e @ 1.. = errno.read_volatile() {
            return Err(Error::Sys(Errno::from_raw(e as i32)));
        }
        let done = (completed.read_volatile() as usize).min(n);
        Ok(ExecOutcome {
            status,
            signal,
            completed: done,
            outputs: (0..done).map(|i| outs.add(i).read()).collect(),
            memory: std::slice::from_raw_parts(mem, done * alen).to_vec(),
        })
    }
}

/// Time `code` cycling through `inputs`: `warmup + reps` repetitions of
/// `iters` calls each, optionally pinned to one CPU. The arena (if any) is
/// loaded once with its single image; calls that write to it see each
/// other's writes.
#[allow(clippy::too_many_arguments)]
pub fn bench(
    code: &[u8],
    inputs: &[Args],
    arena: Option<&Arena>,
    iters: u64,
    reps: usize,
    warmup: usize,
    latency: bool,
    cpu: Option<usize>,
    timeout: Duration,
) -> Result<BenchOutcome, Error> {
    if inputs.is_empty() {
        return Err(Error::NoInputs);
    }
    if let Some(a) = arena {
        a.check(1)?;
    }
    let code = map_code(code)?;
    // Layout: [arena errno: u64][f64; reps]
    let shared = Shared::new(8 + reps * size_of::<f64>())?;
    let errno: *mut u64 = shared.as_mut();
    // SAFETY: the samples follow the u64 header.
    let samples: *mut f64 = unsafe { errno.add(1).cast() };
    let iters = iters.max(1);
    let mut cpuset = CpuSet::new();
    if let Some(c) = cpu {
        cpuset.set(c)?;
    }

    let (status, signal) = run_in_child(timeout, || {
        if cpu.is_some() {
            let _ = sched_setaffinity(Pid::from_raw(0), &cpuset);
        }
        if let Some(a) = arena {
            match a.map() {
                // SAFETY: the image and the arena are both `a.len()` bytes.
                Ok(b) => unsafe { a.copy(a.images.as_ptr(), b) },
                Err(e) => {
                    // SAFETY: the header is in the shared buffer.
                    unsafe { errno.write_volatile(e as u64) };
                    return;
                }
            }
        }
        for r in 0..warmup + reps {
            // SAFETY: as in `execute`; only called on code that passed testing.
            let ticks = unsafe {
                oqed_time(
                    code.as_ptr(),
                    inputs.as_ptr(),
                    inputs.len() as u64,
                    iters,
                    latency as u64,
                )
            };
            if r >= warmup {
                unsafe { samples.add(r - warmup).write(ticks as f64 / iters as f64) };
            }
        }
    })?;

    // SAFETY: the child has exited; the parent is the only user of `shared`.
    if let e @ 1.. = unsafe { errno.read_volatile() } {
        return Err(Error::Sys(Errno::from_raw(e as i32)));
    }
    let samples = if status == Status::Ok {
        // SAFETY: the child has exited and wrote all `reps` samples.
        (0..reps)
            .map(|i| unsafe { samples.add(i).read() })
            .collect()
    } else {
        Vec::new()
    };
    Ok(BenchOutcome {
        status,
        signal,
        samples,
    })
}
