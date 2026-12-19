use std::fs::{self, File};
use std::io;
use std::path::{Path, PathBuf};

use crate::publication::StagingDir;

use super::{
    COMPONENTS_MAGIC, CONNECTIVITY_MAGIC, MANIFEST_MAGIC, NET_DATA_MAGIC, NET_INDEX_MAGIC,
    NET_MAP_MAGIC, WIDTH_RULES_MAGIC, read_header,
};

const GENERATION_PREFIX: &str = "generation-";
const SELECTOR: &str = "current";
const LOCK: &str = "publication.lock";

fn context(path: &Path, err: io::Error) -> String {
    format!("{}: {err}", path.display())
}

fn selected(root: &Path) -> Result<Option<PathBuf>, String> {
    let selector = root.join(SELECTOR);
    let name = match fs::read_to_string(&selector) {
        Ok(name) => name,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(context(&selector, err)),
    };
    let name = name.trim_end();
    if !name.starts_with(GENERATION_PREFIX)
        || !name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
    {
        return Err(format!(
            "{}: invalid cache generation name",
            selector.display()
        ));
    }
    Ok(Some(root.join(name)))
}

fn check_header(path: &Path, magic: &[u8; 8]) -> Result<u64, String> {
    let mut file = File::open(path).map_err(|err| context(path, err))?;
    read_header(&mut file, magic).map_err(|err| format!("{}: {err}", path.display()))
}

fn validate_generation(path: &Path) -> Result<(), String> {
    check_header(&path.join("manifest.bin"), MANIFEST_MAGIC)?;
    check_header(&path.join("components.bin"), COMPONENTS_MAGIC)?;
    check_header(&path.join("net_index.bin"), NET_MAP_MAGIC)?;
    let nets = check_header(&path.join("nets.dat"), NET_DATA_MAGIC)?;
    let index = check_header(&path.join("nets.idx"), NET_INDEX_MAGIC)?;
    let connectivity = check_header(&path.join("connectivity.bin"), CONNECTIVITY_MAGIC)?;
    if nets != index || nets != connectivity {
        return Err(format!("{}: inconsistent cache net counts", path.display()));
    }
    let widths = path.join("width_rules.bin");
    if widths.try_exists().map_err(|err| context(&widths, err))? {
        check_header(&widths, WIDTH_RULES_MAGIC)?;
    }
    Ok(())
}

pub(super) fn publish(
    root: &Path,
    build: impl FnOnce(&Path) -> Result<(), String>,
) -> Result<(), String> {
    fs::create_dir_all(root).map_err(|err| context(root, err))?;
    let staged = StagingDir::new(root, GENERATION_PREFIX).map_err(|err| context(root, err))?;
    let generation = staged.path();
    build(generation)?;
    validate_generation(generation)?;
    let selector = generation.join(SELECTOR);
    fs::write(
        &selector,
        generation.file_name().unwrap().as_encoded_bytes(),
    )
    .map_err(|err| context(&selector, err))?;

    // All publishers and readers synchronize on this stable inode. Build
    // without the lock so readers can keep using the previous generation.
    let lock_path = root.join(LOCK);
    let lock = File::options()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock_path)
        .map_err(|err| context(&lock_path, err))?;
    lock.lock().map_err(|err| context(&lock_path, err))?;
    let previous = selected(root)?;
    let destination = root.join(SELECTOR);
    fs::rename(&selector, &destination).map_err(|err| context(&destination, err))?;
    staged.persist();

    // Only remove a previously published generation. An interrupted build
    // can leave an unselected directory, and another publisher can be staging.
    if let Some(previous) = previous {
        let _ = fs::remove_dir_all(previous);
    }
    Ok(())
}

pub(super) fn read<T>(
    root: &Path,
    load: impl FnOnce(&Path) -> Result<T, String>,
) -> Result<T, String> {
    let lock_path = root.join(LOCK);
    let lock = match File::open(&lock_path) {
        Ok(lock) => lock,
        // A pre-migration reader can keep using the immutable legacy root,
        // even if a writer publishes the first new generation concurrently.
        Err(err) if err.kind() == io::ErrorKind::NotFound => {
            check_header(&root.join("manifest.bin"), MANIFEST_MAGIC)?;
            return load(root);
        }
        Err(err) => return Err(context(&lock_path, err)),
    };
    lock.lock_shared().map_err(|err| context(&lock_path, err))?;
    let generation = selected(root)?;
    let path = generation.as_deref().unwrap_or(root);
    check_header(&path.join("manifest.bin"), MANIFEST_MAGIC)?;
    load(path)
}
