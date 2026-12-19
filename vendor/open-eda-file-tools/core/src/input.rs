//! Custom stream opening and built-in plain/gzip/BGZF detection for text inputs.

use flate2::{Crc, Decompress, FlushDecompress, Status};
use rayon::prelude::*;
use std::fs::File;
use std::io::{self, BufRead, BufReader, Cursor, Read};
use std::path::Path;
use std::sync::{Arc, Mutex, OnceLock};

const GZIP_MAGIC: &[u8] = b"\x1f\x8b";
const INPUT_BUFFER_SIZE: usize = 256 * 1024;
const GZ_IN_BUF_SIZE: usize = 256 * 1024;
const GZ_OUT_BUF_SIZE: usize = 512 * 1024;
const BGZF_BATCH_BLOCKS: usize = 64;

static STREAM_OPENER: OnceLock<Box<StreamOpener>> = OnceLock::new();

/// Opens decoded text for a path, or returns `Ok(None)` to use the built-in
/// plain/gzip file reader. An error is returned to the caller directly.
/// The callback can run concurrently, and each reader must start at byte zero.
pub type StreamOpener = dyn Fn(&Path) -> io::Result<Option<Box<dyn Read + Send>>> + Send + Sync;

/// Register the process-wide opener for LEF, DEF, Liberty, SPEF/DSPF, and SDC
/// source files. Register it before starting readers. A second registration
/// returns [`io::ErrorKind::AlreadyExists`].
pub fn set_stream_opener(opener: Box<StreamOpener>) -> io::Result<()> {
    STREAM_OPENER.set(opener).map_err(|_| {
        io::Error::new(
            io::ErrorKind::AlreadyExists,
            "stream opener already registered",
        )
    })
}

#[doc(hidden)]
pub fn has_gzip_magic(prefix: &[u8]) -> bool {
    prefix.starts_with(GZIP_MAGIC)
}

#[doc(hidden)]
pub fn open(path: &Path) -> io::Result<Box<dyn BufRead + Send>> {
    match open_custom(path)? {
        Some(reader) => Ok(reader),
        None => open_file(path),
    }
}

pub(crate) fn open_custom(path: &Path) -> io::Result<Option<Box<dyn BufRead + Send>>> {
    let Some(opener) = STREAM_OPENER.get() else {
        return Ok(None);
    };
    Ok(opener(path)?.map(|reader| {
        let buffered: Box<dyn BufRead + Send> =
            Box::new(BufReader::with_capacity(INPUT_BUFFER_SIZE, reader));
        buffered
    }))
}

pub(crate) fn open_file(path: &Path) -> io::Result<Box<dyn BufRead + Send>> {
    let mut file = File::open(path)?;
    let (header, length) = read_prefix(&mut file)?;
    Ok(decode(file, &header[..length]))
}

fn read_prefix(mut reader: impl Read) -> io::Result<([u8; 18], usize)> {
    // Peek up to 18 bytes so we can detect gzip magic AND RFC 1952 BGZF framing
    // (`FEXTRA` subfield `BC`) without seeking.
    let mut header = [0u8; 18];
    let mut length = 0;
    while length < header.len() {
        match reader.read(&mut header[length..]) {
            Ok(0) => break,
            Ok(count) => length += count,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        }
    }
    Ok((header, length))
}

fn decode(input: impl Read + Send + 'static, header: &[u8]) -> Box<dyn BufRead + Send> {
    if has_gzip_magic(header) {
        if is_bgzf_header(header) && crate::threads::budget() > 1 {
            return Box::new(BgzfStreamReader::new(input, header));
        }
        return Box::new(FastGzReader::new(input, header));
    }
    let mut prefix = [0; 18];
    prefix[..header.len()].copy_from_slice(header);
    let reader = BufReader::with_capacity(INPUT_BUFFER_SIZE, input);
    Box::new(Cursor::new(prefix).take(header.len() as u64).chain(reader))
}

/// Counts the raw bytes a streaming reader pulls from its file.
struct CountedRead<R> {
    inner: R,
    count: Arc<std::sync::atomic::AtomicUsize>,
}

impl<R: Read> Read for CountedRead<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.inner.read(buf)?;
        self.count
            .fetch_add(n, std::sync::atomic::Ordering::Relaxed);
        Ok(n)
    }
}

/// One streaming pass over a text input (Liberty `memory="low"`).
pub(crate) struct StreamingInput {
    /// The decoded text.
    pub(crate) reader: Box<dyn BufRead + Send>,
    /// For a gzip file: hashes the compressed bytes as they are read, so the
    /// digest matches the in-memory readers'. `None` for plain files and
    /// custom openers, whose digest covers the decoded text the caller sees.
    pub(crate) gzip_digest: Option<DigestInput>,
}

/// Open `path` for one streaming pass, counting raw file bytes into
/// `raw_read` (custom openers count nothing).
pub(crate) fn open_streaming(
    path: &Path,
    raw_read: Arc<std::sync::atomic::AtomicUsize>,
    digest: bool,
) -> io::Result<StreamingInput> {
    if let Some(reader) = open_custom(path)? {
        return Ok(StreamingInput {
            reader,
            gzip_digest: None,
        });
    }
    let mut file = File::open(path)?;
    let (header, length) = read_prefix(&mut file)?;
    let prefix = &header[..length];
    raw_read.fetch_add(length, std::sync::atomic::Ordering::Relaxed);
    let counted = CountedRead {
        inner: file,
        count: raw_read,
    };
    if digest && has_gzip_magic(prefix) {
        let input = DigestInput::new(counted, prefix);
        return Ok(StreamingInput {
            reader: decode(input.clone(), prefix),
            gzip_digest: Some(input),
        });
    }
    Ok(StreamingInput {
        reader: decode(counted, prefix),
        gzip_digest: None,
    })
}

pub(crate) fn format_digest(hash: blake3::Hash) -> String {
    format!("blake3:{}", hash.to_hex())
}

/// Compute the identity of a borrowed input buffer alongside work that uses
/// the same bytes. Both jobs share the reader's Rayon budget.
pub(crate) fn with_digest<T: Send, E: Send>(
    bytes: &[u8],
    parse: impl FnOnce() -> Result<T, E> + Send,
    check: impl Fn() -> Result<(), E> + Send,
) -> Result<(T, String), E> {
    let parallel = bytes.len() >= 1024 * 1024 && crate::threads::budget() > 1;
    let digest = move || {
        let mut hasher = blake3::Hasher::new();
        for chunk in bytes.chunks(8 * 1024 * 1024) {
            check()?;
            if parallel {
                hasher.update_rayon(chunk);
            } else {
                hasher.update(chunk);
            }
        }
        check()?;
        Ok(format_digest(hasher.finalize()))
    };
    if parallel {
        let (parsed, hash) = crate::threads::install(|| rayon::join(parse, digest));
        Ok((parsed?, hash?))
    } else {
        Ok((parse()?, digest()?))
    }
}

/// Hash streaming input below the decompressor. A second handle can finish
/// reading the raw stream if the decoder stops after the last gzip member.
#[derive(Clone)]
pub(crate) struct DigestInput(Arc<Mutex<(Box<dyn Read + Send>, blake3::Hasher)>>);

impl DigestInput {
    fn new(reader: impl Read + Send + 'static, prefix: &[u8]) -> Self {
        let mut digest = blake3::Hasher::new();
        digest.update(prefix);
        Self(Arc::new(Mutex::new((Box::new(reader), digest))))
    }

    pub(crate) fn finish(mut self) -> io::Result<String> {
        io::copy(&mut self, &mut io::sink())?;
        Ok(format_digest(self.0.lock().unwrap().1.finalize()))
    }
}

impl Read for DigestInput {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        let (reader, digest) = &mut *self.0.lock().unwrap();
        let count = reader.read(bytes)?;
        digest.update(&bytes[..count]);
        Ok(count)
    }
}

/// Open a decoded stream and track the identity of its original bytes.
pub(crate) fn open_with_digest(path: &Path) -> io::Result<(Box<dyn BufRead + Send>, DigestInput)> {
    if let Some(reader) = open_custom(path)? {
        let input = DigestInput::new(reader, &[]);
        return Ok((
            Box::new(BufReader::with_capacity(INPUT_BUFFER_SIZE, input.clone())),
            input,
        ));
    }
    let mut file = File::open(path)?;
    let (header, length) = read_prefix(&mut file)?;
    let prefix = &header[..length];
    let input = DigestInput::new(file, prefix);
    Ok((decode(input.clone(), prefix), input))
}

/// Buffer a complete LEF or PEX input. For gzip, collect the digest as the
/// decoder reads the compressed bytes. For plain/custom input the caller can
/// hash the returned buffer in parallel with parsing it.
pub(crate) fn read_bytes(path: &Path, digest: bool) -> io::Result<(Vec<u8>, Option<String>)> {
    if let Some(mut reader) = open_custom(path)? {
        let mut bytes = Vec::new();
        reader.read_to_end(&mut bytes)?;
        return Ok((bytes, None));
    }
    let mut file = File::open(path)?;
    let meta = file.metadata()?;
    let (header, length) = read_prefix(&mut file)?;
    let prefix = &header[..length];
    if has_gzip_magic(prefix) {
        let mut bytes = Vec::with_capacity((meta.len() as usize).saturating_mul(4).min(256 << 20));
        if digest {
            let input = DigestInput::new(file, prefix);
            decode(input.clone(), prefix).read_to_end(&mut bytes)?;
            return Ok((bytes, Some(input.finish()?)));
        }
        decode(file, prefix).read_to_end(&mut bytes)?;
        return Ok((bytes, None));
    }

    let file_len = if meta.is_file() {
        meta.len() as usize
    } else {
        length
    };
    #[cfg(unix)]
    if file_len >= 4 * 1024 * 1024 && crate::threads::budget() > 1 {
        use std::io::{Seek, SeekFrom};
        use std::os::unix::fs::FileExt;
        const CHUNK: usize = 1024 * 1024;
        let mut bytes = vec![0; file_len + 1];
        bytes.truncate(file_len);
        bytes[..length].copy_from_slice(prefix);
        crate::threads::install(|| {
            bytes
                .par_chunks_mut(CHUNK)
                .enumerate()
                .try_for_each(|(i, chunk)| {
                    let skip = if i == 0 { length } else { 0 };
                    file.read_exact_at(&mut chunk[skip..], (i * CHUNK + skip) as u64)
                })
        })?;
        file.seek(SeekFrom::Start(file_len as u64))?;
        file.read_to_end(&mut bytes)?;
        return Ok((bytes, None));
    }
    let mut bytes = Vec::with_capacity(file_len.saturating_add(1));
    bytes.extend_from_slice(prefix);
    file.read_to_end(&mut bytes)?;
    Ok((bytes, None))
}

fn is_bgzf_header(hdr: &[u8]) -> bool {
    if hdr.len() < 18 || hdr[0] != 0x1f || hdr[1] != 0x8b || hdr[2] != 0x08 || hdr[3] != 0x04 {
        return false;
    }
    let xlen = u16::from_le_bytes([hdr[10], hdr[11]]) as usize;
    xlen >= 6 && hdr[12] == b'B' && hdr[13] == b'C' && u16::from_le_bytes([hdr[14], hdr[15]]) == 2
}

// ---------------------------------------------------------------------------
// Direct `zlib-rs` `Decompress::new_gzip(15)` streaming `BufRead` reader
// ---------------------------------------------------------------------------

/// High-throughput multi-member gzip `BufRead` reader backed directly by
/// `flate2::Decompress::new_gzip(15)` (`zlib-rs`). Avoids `BufReader::new`'s
/// 8 KiB double-buffering and decompresses straight into large caller buffers
/// (such as `Lexer`'s 1 MiB buffer) with zero extra copies.
struct FastGzReader<R> {
    file: R,
    in_buf: Vec<u8>,
    in_pos: usize,
    in_end: usize,
    in_eof: bool,
    out_buf: Vec<u8>,
    out_pos: usize,
    out_end: usize,
    decompressor: Decompress,
    done: bool,
}

impl<R: Read> FastGzReader<R> {
    fn new(file: R, prefix: &[u8]) -> Self {
        let mut in_buf = vec![0u8; GZ_IN_BUF_SIZE];
        in_buf[..prefix.len()].copy_from_slice(prefix);
        Self {
            file,
            in_buf,
            in_pos: 0,
            in_end: prefix.len(),
            in_eof: false,
            out_buf: Vec::new(),
            out_pos: 0,
            out_end: 0,
            decompressor: Decompress::new_gzip(15),
            done: prefix.is_empty(),
        }
    }

    fn refill_input(&mut self) -> io::Result<bool> {
        if self.in_eof {
            return Ok(self.in_pos < self.in_end);
        }
        let rem = self.in_end - self.in_pos;
        if rem > 0 && self.in_pos > 0 {
            self.in_buf.copy_within(self.in_pos..self.in_end, 0);
        }
        self.in_pos = 0;
        self.in_end = rem;
        while self.in_end < self.in_buf.len() {
            match self.file.read(&mut self.in_buf[self.in_end..]) {
                Ok(0) => {
                    self.in_eof = true;
                    break;
                }
                Ok(n) => {
                    self.in_end += n;
                    // Return once we have a healthy chunk rather than blocking on pipes.
                    if self.in_end >= 32 * 1024 {
                        break;
                    }
                }
                Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                Err(err) => return Err(err),
            }
        }
        Ok(self.in_pos < self.in_end)
    }

    /// Inflate directly into `dst`, returning the number of bytes produced (0 at EOF).
    fn inflate_into(&mut self, dst: &mut [u8]) -> io::Result<usize> {
        if self.done || dst.is_empty() {
            return Ok(0);
        }
        let mut total_written = 0usize;
        while total_written < dst.len() && !self.done {
            if self.in_pos >= self.in_end && !self.refill_input()? {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "truncated gzip stream",
                ));
            }
            let prev_in = self.decompressor.total_in();
            let prev_out = self.decompressor.total_out();
            let status = self
                .decompressor
                .decompress(
                    &self.in_buf[self.in_pos..self.in_end],
                    &mut dst[total_written..],
                    FlushDecompress::None,
                )
                .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
            let consumed = (self.decompressor.total_in() - prev_in) as usize;
            let produced = (self.decompressor.total_out() - prev_out) as usize;
            self.in_pos += consumed;
            total_written += produced;

            match status {
                Status::Ok | Status::BufError => {
                    if consumed == 0 && produced == 0 {
                        if self.in_pos < self.in_end && total_written > 0 {
                            break;
                        }
                        if !self.refill_input()? {
                            return Err(io::Error::new(
                                io::ErrorKind::UnexpectedEof,
                                "truncated gzip stream",
                            ));
                        }
                    }
                }
                Status::StreamEnd => {
                    // Check for a concatenated gzip member (RFC 1952 multi-member).
                    if self.in_end - self.in_pos < 2 && !self.in_eof {
                        let _ = self.refill_input()?;
                    }
                    if self.in_end - self.in_pos >= 2
                        && self.in_buf[self.in_pos] == 0x1f
                        && self.in_buf[self.in_pos + 1] == 0x8b
                    {
                        self.decompressor = Decompress::new_gzip(15);
                    } else {
                        self.done = true;
                        break;
                    }
                }
            }
        }
        Ok(total_written)
    }
}

impl<R: Read> Read for FastGzReader<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.out_pos < self.out_end {
            let avail = self.out_end - self.out_pos;
            let n = avail.min(buf.len());
            buf[..n].copy_from_slice(&self.out_buf[self.out_pos..self.out_pos + n]);
            self.out_pos += n;
            return Ok(n);
        }
        // Large reads (e.g., `Lexer`'s 1 MiB buffer) inflate directly into `buf`
        // with zero intermediate output buffer copy.
        if buf.len() >= 32 * 1024 {
            return self.inflate_into(buf);
        }
        let filled = self.fill_buf()?;
        let n = filled.len().min(buf.len());
        buf[..n].copy_from_slice(&filled[..n]);
        self.consume(n);
        Ok(n)
    }
}

impl<R: Read> BufRead for FastGzReader<R> {
    fn fill_buf(&mut self) -> io::Result<&[u8]> {
        if self.out_pos >= self.out_end {
            if self.out_buf.is_empty() {
                self.out_buf.resize(GZ_OUT_BUF_SIZE, 0);
            }
            self.out_pos = 0;
            // Temporarily detach `out_buf` to satisfy the borrow checker.
            let mut out = std::mem::take(&mut self.out_buf);
            let res = self.inflate_into(&mut out);
            self.out_buf = out;
            self.out_end = res?;
        }
        Ok(&self.out_buf[self.out_pos..self.out_end])
    }

    fn consume(&mut self, amt: usize) {
        self.out_pos = (self.out_pos + amt).min(self.out_end);
    }
}

// ---------------------------------------------------------------------------
// Streaming parallel BGZF block reader (decompresses 64-block waves on demand)
// ---------------------------------------------------------------------------

/// Streaming parallel BGZF reader. Decompresses waves of up to 64 BGZF blocks
/// (~4 MiB uncompressed) in parallel across Rayon workers, so early-exit scans
/// (like `END COMPONENTS`) never decompress the rest of the file. Falls back
/// transparently to `FastGzReader` if any block is not strict BGZF.
struct BgzfStreamReader<R> {
    state: BgzfState<R>,
}

enum BgzfState<R> {
    Parallel {
        file: R,
        pending: Vec<u8>,
        eof: bool,
        out_buf: Vec<u8>,
        out_pos: usize,
        out_end: usize,
    },
    Fallback(FastGzReader<R>),
    Transitioning,
}

impl<R: Read> BgzfStreamReader<R> {
    fn new(file: R, prefix: &[u8]) -> Self {
        let mut pending = Vec::with_capacity(2 * 1024 * 1024);
        pending.extend_from_slice(prefix);
        Self {
            state: BgzfState::Parallel {
                file,
                pending,
                eof: false,
                out_buf: Vec::new(),
                out_pos: 0,
                out_end: 0,
            },
        }
    }

    fn refill_wave(&mut self) -> io::Result<()> {
        let BgzfState::Parallel {
            file,
            pending,
            eof,
            out_buf,
            out_pos,
            out_end,
        } = &mut self.state
        else {
            return Ok(());
        };

        // Read enough compressed data to cover ~64 BGZF blocks (~2 MiB compressed).
        const TARGET_READ: usize = 2 * 1024 * 1024;
        while !*eof && pending.len() < TARGET_READ {
            let old_len = pending.len();
            pending.resize(old_len + 256 * 1024, 0);
            match file.read(&mut pending[old_len..]) {
                Ok(0) => {
                    pending.truncate(old_len);
                    *eof = true;
                    break;
                }
                Ok(n) => {
                    pending.truncate(old_len + n);
                }
                Err(err) if err.kind() == io::ErrorKind::Interrupted => {
                    pending.truncate(old_len);
                    continue;
                }
                Err(err) => {
                    pending.truncate(old_len);
                    return Err(err);
                }
            }
        }

        if pending.is_empty() {
            *out_pos = 0;
            *out_end = 0;
            return Ok(());
        }

        // Parse up to `BGZF_BATCH_BLOCKS` complete BGZF blocks from `pending`.
        let mut blocks: Vec<(usize, usize, usize, usize)> = Vec::with_capacity(BGZF_BATCH_BLOCKS);
        let mut pos = 0usize;
        let mut total_out = 0usize;
        let mut non_bgzf = false;

        while blocks.len() < BGZF_BATCH_BLOCKS && pos < pending.len() {
            if pos + 18 > pending.len() {
                if *eof {
                    non_bgzf = true;
                }
                break;
            }
            if pending[pos] != 0x1f
                || pending[pos + 1] != 0x8b
                || pending[pos + 2] != 0x08
                || pending[pos + 3] != 0x04
            {
                non_bgzf = true;
                break;
            }
            let xlen = u16::from_le_bytes([pending[pos + 10], pending[pos + 11]]) as usize;
            let extra_end = pos + 12 + xlen;
            if extra_end + 8 > pending.len() {
                if *eof {
                    non_bgzf = true;
                }
                break;
            }
            let mut sub = pos + 12;
            let mut bsize = None;
            while sub + 4 <= extra_end {
                let si1 = pending[sub];
                let si2 = pending[sub + 1];
                let slen = u16::from_le_bytes([pending[sub + 2], pending[sub + 3]]) as usize;
                sub += 4;
                if sub + slen > extra_end {
                    break;
                }
                if si1 == b'B' && si2 == b'C' && slen == 2 {
                    bsize = Some(u16::from_le_bytes([pending[sub], pending[sub + 1]]) as usize);
                    break;
                }
                sub += slen;
            }
            let Some(block_len) = bsize.and_then(|b| b.checked_add(1)) else {
                non_bgzf = true;
                break;
            };
            if block_len < 28 {
                non_bgzf = true;
                break;
            }
            if pos + block_len > pending.len() {
                if *eof {
                    non_bgzf = true;
                }
                break;
            }
            let isize_off = pos + block_len - 4;
            let isize_val = u32::from_le_bytes([
                pending[isize_off],
                pending[isize_off + 1],
                pending[isize_off + 2],
                pending[isize_off + 3],
            ]) as usize;
            if isize_val > 65_536 {
                non_bgzf = true;
                break;
            }
            blocks.push((pos, block_len, xlen, isize_val));
            total_out += isize_val;
            pos += block_len;
        }

        if blocks.is_empty() && non_bgzf {
            // Switch seamlessly to `FastGzReader` for any remaining bytes.
            let BgzfState::Parallel {
                file, pending, eof, ..
            } = std::mem::replace(&mut self.state, BgzfState::Transitioning)
            else {
                unreachable!();
            };
            let mut fb = FastGzReader::new(file, &[]);
            let pending_len = pending.len();
            if pending_len > fb.in_buf.len() {
                fb.in_buf = pending;
            } else {
                fb.in_buf[..pending_len].copy_from_slice(&pending);
            }
            fb.in_end = pending_len;
            fb.in_pos = 0;
            fb.in_eof = eof;
            fb.done = pending_len == 0 && eof;
            self.state = BgzfState::Fallback(fb);
            return Ok(());
        }

        if total_out == 0 {
            // Empty BGZF EOF marker block(s): consume and recurse if more data remains.
            pending.drain(..pos);
            *out_pos = 0;
            *out_end = 0;
            if !pending.is_empty() || !*eof {
                return self.refill_wave();
            }
            return Ok(());
        }

        out_buf.resize(total_out, 0);
        let mut tasks: Vec<(usize, usize, usize, &mut [u8])> = Vec::with_capacity(blocks.len());
        let mut rem = out_buf.as_mut_slice();
        for &(in_start, in_len, xlen, out_len) in &blocks {
            let (head, tail) = rem.split_at_mut(out_len);
            tasks.push((in_start, in_len, xlen, head));
            rem = tail;
        }

        let pending_ref: &[u8] = pending;
        crate::threads::install(|| {
            tasks.into_par_iter().try_for_each_init(
                || Decompress::new(false),
                |dec, (in_start, in_len, xlen, dst)| {
                    let block = &pending_ref[in_start..in_start + in_len];
                    let payload_start = 12 + xlen;
                    let trailer_start = block.len() - 8;
                    let expected_crc = u32::from_le_bytes([
                        block[trailer_start],
                        block[trailer_start + 1],
                        block[trailer_start + 2],
                        block[trailer_start + 3],
                    ]);
                    dec.reset(false);
                    let status = dec
                        .decompress(
                            &block[payload_start..trailer_start],
                            dst,
                            FlushDecompress::Finish,
                        )
                        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
                    if status != Status::StreamEnd || dec.total_out() as usize != dst.len() {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            "corrupt BGZF block",
                        ));
                    }
                    let mut crc = Crc::new();
                    crc.update(dst);
                    if crc.sum() != expected_crc {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            "BGZF CRC32 mismatch",
                        ));
                    }
                    Ok(())
                },
            )
        })?;

        pending.drain(..pos);
        *out_pos = 0;
        *out_end = total_out;
        Ok(())
    }
}

impl<R: Read> Read for BgzfStreamReader<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let filled = self.fill_buf()?;
        let n = filled.len().min(buf.len());
        buf[..n].copy_from_slice(&filled[..n]);
        self.consume(n);
        Ok(n)
    }
}

impl<R: Read> BufRead for BgzfStreamReader<R> {
    fn fill_buf(&mut self) -> io::Result<&[u8]> {
        let needs_refill = matches!(
            &self.state,
            BgzfState::Parallel {
                out_pos,
                out_end,
                ..
            } if *out_pos >= *out_end
        );
        if needs_refill {
            self.refill_wave()?;
        }
        match &mut self.state {
            BgzfState::Parallel {
                out_buf,
                out_pos,
                out_end,
                ..
            } => Ok(&out_buf[*out_pos..*out_end]),
            BgzfState::Fallback(fb) => fb.fill_buf(),
            BgzfState::Transitioning => Ok(&[]),
        }
    }

    fn consume(&mut self, amt: usize) {
        match &mut self.state {
            BgzfState::Parallel {
                out_pos, out_end, ..
            } => *out_pos = (*out_pos + amt).min(*out_end),
            BgzfState::Fallback(fb) => fb.consume(amt),
            BgzfState::Transitioning => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::write::GzEncoder;
    use flate2::{Compress, Compression, FlushCompress};
    use std::io::Write;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    fn tmp_path(name: &str) -> PathBuf {
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        std::env::temp_dir().join(format!(
            "input_test_{}_{}_{}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed),
            name
        ))
    }

    fn gzip_bytes(data: &[u8]) -> Vec<u8> {
        let mut enc = GzEncoder::new(Vec::new(), Compression::default());
        enc.write_all(data).unwrap();
        enc.finish().unwrap()
    }

    fn bgzf_bytes(data: &[u8]) -> Vec<u8> {
        const BLOCK: usize = 16_384;
        let mut out = Vec::new();
        for chunk in data.chunks(BLOCK) {
            let mut comp = Compress::new(Compression::default(), false);
            let mut cdata = vec![0u8; chunk.len() + 64];
            comp.compress(chunk, &mut cdata, FlushCompress::Finish)
                .unwrap();
            cdata.truncate(comp.total_out() as usize);
            let mut crc = flate2::Crc::new();
            crc.update(chunk);
            let bsize = (18 + cdata.len() + 8 - 1) as u16;
            out.extend_from_slice(&[0x1f, 0x8b, 8, 4, 0, 0, 0, 0, 0, 255]);
            out.extend_from_slice(&6u16.to_le_bytes());
            out.extend_from_slice(b"BC");
            out.extend_from_slice(&2u16.to_le_bytes());
            out.extend_from_slice(&bsize.to_le_bytes());
            out.extend_from_slice(&cdata);
            out.extend_from_slice(&crc.sum().to_le_bytes());
            out.extend_from_slice(&(chunk.len() as u32).to_le_bytes());
        }
        // Empty BGZF EOF block
        let mut comp = Compress::new(Compression::default(), false);
        let mut cdata = vec![0u8; 32];
        comp.compress(&[], &mut cdata, FlushCompress::Finish)
            .unwrap();
        cdata.truncate(comp.total_out() as usize);
        let bsize = (18 + cdata.len() + 8 - 1) as u16;
        out.extend_from_slice(&[0x1f, 0x8b, 8, 4, 0, 0, 0, 0, 0, 255]);
        out.extend_from_slice(&6u16.to_le_bytes());
        out.extend_from_slice(b"BC");
        out.extend_from_slice(&2u16.to_le_bytes());
        out.extend_from_slice(&bsize.to_le_bytes());
        out.extend_from_slice(&cdata);
        out.extend_from_slice(&0u32.to_le_bytes());
        out.extend_from_slice(&0u32.to_le_bytes());
        out
    }

    #[test]
    fn fast_gz_reader_handles_multi_member_small_and_large_reads() {
        let part1: Vec<u8> = (0..120_000).map(|i| b'A' + (i % 26) as u8).collect();
        let part2: Vec<u8> = (0..85_000).map(|i| b'0' + (i % 10) as u8).collect();
        let mut expected = part1.clone();
        expected.extend_from_slice(&part2);

        let mut gz = gzip_bytes(&part1);
        gz.extend_from_slice(&gzip_bytes(&part2));

        let path = tmp_path("multi.gz");
        std::fs::write(&path, &gz).unwrap();

        // Small trickle reads (exercises buffered BufRead path)
        let mut r = open_file(&path).unwrap();
        let mut got_small = Vec::new();
        let mut tiny = [0u8; 7];
        loop {
            let n = r.read(&mut tiny).unwrap();
            if n == 0 {
                break;
            }
            got_small.extend_from_slice(&tiny[..n]);
        }
        assert_eq!(got_small, expected);

        // Large caller buffer reads (exercises zero-copy direct inflation path)
        let mut r = open_file(&path).unwrap();
        let mut got_large = Vec::new();
        let mut big = vec![0u8; 64 * 1024];
        loop {
            let n = r.read(&mut big).unwrap();
            if n == 0 {
                break;
            }
            got_large.extend_from_slice(&big[..n]);
        }
        assert_eq!(got_large, expected);

        // Corrupt CRC32 must fail
        let mut bad = gz;
        let len = bad.len();
        bad[len - 6] ^= 0xff;
        std::fs::write(&path, &bad).unwrap();
        let mut r = open_file(&path).unwrap();
        let mut sink = Vec::new();
        assert!(r.read_to_end(&mut sink).is_err());

        std::fs::remove_file(&path).unwrap();
    }

    #[test]
    fn bgzf_stream_reader_matches_raw_and_rejects_corrupt_crc() {
        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        struct Restore;
        impl Drop for Restore {
            fn drop(&mut self) {
                let _ = crate::threads::set_threads(None);
            }
        }
        let _restore = Restore;

        let expected: Vec<u8> = (0..200_000)
            .map(|i| b'a' + ((i * 7 + i / 31) % 26) as u8)
            .collect();
        let bgzf = bgzf_bytes(&expected);

        let path = tmp_path("sample.bgzf.gz");
        std::fs::write(&path, &bgzf).unwrap();

        for threads in [1, 4] {
            crate::threads::set_threads(Some(threads)).unwrap();
            let mut r = open_file(&path).unwrap();
            let mut got = Vec::new();
            r.read_to_end(&mut got).unwrap();
            assert_eq!(got, expected, "threads={threads}");
        }

        // Corrupt CRC inside the first block must fail
        crate::threads::set_threads(Some(4)).unwrap();
        let mut bad = bgzf;
        let bsize = u16::from_le_bytes([bad[16], bad[17]]) as usize + 1;
        bad[bsize - 8] ^= 0x55;
        std::fs::write(&path, &bad).unwrap();
        let mut r = open_file(&path).unwrap();
        let mut sink = Vec::new();
        assert!(r.read_to_end(&mut sink).is_err());

        std::fs::remove_file(&path).unwrap();
    }
}
