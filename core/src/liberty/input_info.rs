//! Pre-parse facts about a Liberty input: its format, its decompressed size,
//! and the parser's own memory model, read without parsing (issue #56).
//!
//! The size comes from what the file already records: `st_size` for plain
//! text, the sum of block `ISIZE`s for BGZF, and the trailer `ISIZE` for
//! single-member gzip (the size mod 2^32, disambiguated past 4 GiB by the
//! ratio of the stream's start, see `gzip_pipe::text_size_from_parts`). Only
//! the header, the trailer and at most a few MiB of the stream are read.

use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom};
use std::path::Path;

use super::gzip_pipe;

/// How a Liberty input is stored.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InputFormat {
    /// Uncompressed text.
    Plain,
    /// gzip (single- or multi-member, not BGZF).
    Gzip,
    /// gzip in BGZF blocks (`FEXTRA` subfield `BC`).
    Bgzf,
    /// Decoded by a registered stream opener: sizes are unknown.
    Custom,
}

impl InputFormat {
    /// Lower-case name: `plain`, `gzip`, `bgzf` or `custom`.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Plain => "plain",
            Self::Gzip => "gzip",
            Self::Bgzf => "bgzf",
            Self::Custom => "custom",
        }
    }
}

/// Parse memory above the input buffers, per byte of text, when tables are
/// parsed. Measured peaks above the held input: 2.26-2.27x on replicated
/// NLDM text, 0.8x on ASAP7 CCS (2026-12-17); rounded up.
pub const TABLE_PARSE_FACTOR: f64 = 2.5;
/// The same with `skip_tables=True`: measured 0.83x (NLDM) and 0.08x (CCS).
pub const STRUCTURE_PARSE_FACTOR: f64 = 1.0;

/// What a Liberty input is and what parsing it costs, known before parsing.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InputInfo {
    pub format: InputFormat,
    /// Bytes on disk (0 for a custom stream whose path is not a file).
    pub file_bytes: u64,
    /// Decompressed text bytes; `None` when the input does not record them.
    pub text_bytes: Option<u64>,
    /// `false` when a gzip trailer admitted several sizes (text of 4 GiB or
    /// more) and the stream's start chose one. A multi-member gzip records
    /// only its last member, so its size is a guess too, flagged exact.
    pub text_bytes_exact: bool,
}

impl InputInfo {
    /// Bytes every parse holds, whatever cells it selects: the whole text,
    /// plus the compressed bytes for gzip. Selecting fewer cells or table
    /// kinds never goes below this.
    pub fn floor_bytes(&self) -> Option<u64> {
        let text = self.text_bytes?;
        Some(match self.format {
            InputFormat::Gzip | InputFormat::Bgzf => text.saturating_add(self.file_bytes),
            InputFormat::Plain | InputFormat::Custom => text,
        })
    }

    /// Upper estimate of the peak memory a parse adds: the floor plus
    /// [`TABLE_PARSE_FACTOR`] (or, with `skip_tables`,
    /// [`STRUCTURE_PARSE_FACTOR`]) times the text. Cell selection and
    /// `skip_kinds` lower the real peak toward [`Self::floor_bytes`].
    pub fn estimated_peak_bytes(&self, skip_tables: bool) -> Option<u64> {
        let factor = if skip_tables {
            STRUCTURE_PARSE_FACTOR
        } else {
            TABLE_PARSE_FACTOR
        };
        let text = self.text_bytes?;
        Some(
            self.floor_bytes()?
                .saturating_add((text as f64 * factor).ceil() as u64),
        )
    }
}

/// Bytes of a single-member stream read to sample its compression ratio.
const HEAD_SAMPLE_BYTES: u64 = 4 * 1024 * 1024;

/// Describe the Liberty input at `path` without parsing it.
pub fn input_info(path: &Path) -> io::Result<InputInfo> {
    if crate::input::open_custom(path)?.is_some() {
        let file_bytes = std::fs::metadata(path).map(|m| m.len()).unwrap_or(0);
        return Ok(InputInfo {
            format: InputFormat::Custom,
            file_bytes,
            text_bytes: None,
            text_bytes_exact: false,
        });
    }
    let mut file = File::open(path)?;
    let file_bytes = file.metadata()?.len();
    let mut header = [0u8; 18];
    let header_len = read_up_to(&mut file, &mut header)?;
    if !crate::input::has_gzip_magic(&header[..header_len]) {
        return Ok(InputInfo {
            format: InputFormat::Plain,
            file_bytes,
            text_bytes: Some(file_bytes),
            text_bytes_exact: true,
        });
    }
    if let Some(text) = bgzf_text_bytes(&mut file, file_bytes)? {
        return Ok(InputInfo {
            format: InputFormat::Bgzf,
            file_bytes,
            text_bytes: Some(text),
            text_bytes_exact: true,
        });
    }
    let gzip = |text_bytes, text_bytes_exact| InputInfo {
        format: InputFormat::Gzip,
        file_bytes,
        text_bytes,
        text_bytes_exact,
    };
    if file_bytes < 18 {
        return Ok(gzip(None, false));
    }
    let mut trailer = [0u8; 8];
    file.seek(SeekFrom::Start(file_bytes - 8))?;
    file.read_exact(&mut trailer)?;
    let head_len = file_bytes.saturating_sub(8).min(HEAD_SAMPLE_BYTES) as usize;
    let mut head = vec![0u8; head_len];
    file.seek(SeekFrom::Start(0))?;
    file.read_exact(&mut head)?;
    let size = gzip_pipe::text_size_from_parts(&head, &trailer, file_bytes as usize);
    Ok(match size {
        Some(size) => gzip(Some(size.bytes as u64), size.exact),
        None => gzip(None, false),
    })
}

fn read_up_to(file: &mut File, buf: &mut [u8]) -> io::Result<usize> {
    let mut filled = 0;
    while filled < buf.len() {
        match file.read(&mut buf[filled..]) {
            Ok(0) => break,
            Ok(n) => filled += n,
            Err(err) if err.kind() == io::ErrorKind::Interrupted => {}
            Err(err) => return Err(err),
        }
    }
    Ok(filled)
}

/// The text size of a BGZF file, summing block `ISIZE`s, or `None` when any
/// block is not strict BGZF. Reads 18 + XLEN bytes and 4 bytes per 64 KiB
/// block, never the payload.
fn bgzf_text_bytes(file: &mut File, file_bytes: u64) -> io::Result<Option<u64>> {
    let mut pos = 0u64;
    let mut total = 0u64;
    let mut blocks = 0usize;
    let mut fixed = [0u8; 12];
    while pos < file_bytes {
        file.seek(SeekFrom::Start(pos))?;
        if read_up_to(file, &mut fixed)? < 12 {
            return Ok(None);
        }
        if fixed[..4] != [0x1f, 0x8b, 0x08, 0x04] {
            return Ok(None);
        }
        let xlen = u16::from_le_bytes([fixed[10], fixed[11]]) as usize;
        let mut extra = vec![0u8; xlen];
        if read_up_to(file, &mut extra)? < xlen {
            return Ok(None);
        }
        let mut sub = 0usize;
        let mut bsize = None;
        while sub + 4 <= xlen {
            let slen = u16::from_le_bytes([extra[sub + 2], extra[sub + 3]]) as usize;
            if extra[sub] == b'B' && extra[sub + 1] == b'C' && slen == 2 && sub + 6 <= xlen {
                bsize = Some(u16::from_le_bytes([extra[sub + 4], extra[sub + 5]]) as u64);
                break;
            }
            sub += 4 + slen;
        }
        let Some(bsize) = bsize else {
            return Ok(None);
        };
        let block_len = bsize + 1;
        if block_len < 28 || pos + block_len > file_bytes {
            return Ok(None);
        }
        let mut isize = [0u8; 4];
        file.seek(SeekFrom::Start(pos + block_len - 4))?;
        file.read_exact(&mut isize)?;
        total += u32::from_le_bytes(isize) as u64;
        blocks += 1;
        pos += block_len;
    }
    Ok((blocks >= 2).then_some(total))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn text() -> String {
        let mut text = String::from("library (t) {\n");
        for i in 0..2000 {
            text.push_str(&format!("  cell (C{i}) {{ area : {i}.5; }}\n"));
        }
        text.push_str("}\n");
        text
    }

    fn tmp(name: &str, bytes: &[u8]) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("oeft-input-info-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join(name);
        std::fs::write(&path, bytes).unwrap();
        path
    }

    #[test]
    fn plain_text_size_is_the_file_size() {
        let text = text();
        let info = input_info(&tmp("a.lib", text.as_bytes())).unwrap();
        assert_eq!(info.format, InputFormat::Plain);
        assert_eq!(info.text_bytes, Some(text.len() as u64));
        assert!(info.text_bytes_exact);
        assert_eq!(info.floor_bytes(), Some(text.len() as u64));
        let peak = info.estimated_peak_bytes(false).unwrap();
        assert_eq!(
            peak,
            text.len() as u64 + (text.len() as f64 * 2.5).ceil() as u64
        );
        assert!(info.estimated_peak_bytes(true).unwrap() < peak);
    }

    #[test]
    fn gzip_text_size_comes_from_the_trailer() {
        let text = text();
        let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(text.as_bytes()).unwrap();
        let gz = enc.finish().unwrap();
        let info = input_info(&tmp("a.lib.gz", &gz)).unwrap();
        assert_eq!(info.format, InputFormat::Gzip);
        assert_eq!(info.file_bytes, gz.len() as u64);
        assert_eq!(info.text_bytes, Some(text.len() as u64));
        assert!(info.text_bytes_exact);
        assert_eq!(info.floor_bytes(), Some((text.len() + gz.len()) as u64));
    }

    #[test]
    fn bgzf_text_size_sums_the_blocks() {
        let text = text();
        let mut bgzf = Vec::new();
        for chunk in text.as_bytes().chunks(10_000) {
            let mut enc =
                flate2::write::DeflateEncoder::new(Vec::new(), flate2::Compression::default());
            enc.write_all(chunk).unwrap();
            let payload = enc.finish().unwrap();
            let bsize = (payload.len() + 25) as u16;
            bgzf.extend_from_slice(&[
                0x1f, 0x8b, 8, 4, 0, 0, 0, 0, 0, 0xff, 6, 0, b'B', b'C', 2, 0,
            ]);
            bgzf.extend_from_slice(&bsize.to_le_bytes());
            bgzf.extend_from_slice(&payload);
            let mut crc = flate2::Crc::new();
            crc.update(chunk);
            bgzf.extend_from_slice(&crc.sum().to_le_bytes());
            bgzf.extend_from_slice(&(chunk.len() as u32).to_le_bytes());
        }
        let info = input_info(&tmp("b.lib.gz", &bgzf)).unwrap();
        assert_eq!(info.format, InputFormat::Bgzf);
        assert_eq!(info.text_bytes, Some(text.len() as u64));
        assert!(info.text_bytes_exact);
    }
}
