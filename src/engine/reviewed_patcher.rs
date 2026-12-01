//! Strict outcomes for compiled native Patcher translations only.
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    io::Read,
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};

pub(super) type Manifest = BTreeMap<String, (u64, String)>;
pub(super) struct Before {
    files: Manifest,
}

#[cfg(unix)]
#[derive(Clone, Copy, Debug, Eq, PartialEq, Hash)]
pub(super) struct FileStamp {
    dev: u64,
    ino: u64,
    size: u64,
    mtime_sec: i64,
    mtime_nsec: i64,
    ctime_sec: i64,
    ctime_nsec: i64,
}

#[cfg(unix)]
impl FileStamp {
    pub(super) fn from_metadata(meta: &std::fs::Metadata) -> Self {
        use std::os::unix::fs::MetadataExt;
        Self {
            dev: meta.dev(),
            ino: meta.ino(),
            size: meta.len(),
            mtime_sec: meta.mtime(),
            mtime_nsec: meta.mtime_nsec(),
            ctime_sec: meta.ctime(),
            ctime_nsec: meta.ctime_nsec(),
        }
    }

    fn is_cacheable(&self, now_sec: i64) -> bool {
        // Leave a 2-second grace window so files written on coarse timer ticks
        // are never served from cache across an in-place rewrite.
        self.mtime_sec <= now_sec.saturating_sub(2) && self.ctime_sec <= now_sec.saturating_sub(2)
    }
}

#[cfg(unix)]
static IDENTITY_CACHE: std::sync::OnceLock<
    std::sync::Mutex<std::collections::HashMap<FileStamp, String>>,
> = std::sync::OnceLock::new();

#[cfg(unix)]
fn unix_now_sec() -> Option<i64> {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .ok()
        .and_then(|d| i64::try_from(d.as_secs()).ok())
}

#[cfg(unix)]
pub(super) fn sentinel_time() -> std::time::SystemTime {
    std::time::UNIX_EPOCH + std::time::Duration::from_secs(1)
}

#[cfg(unix)]
pub(super) fn stamp_sentinel(path: &Path) -> Option<FileStamp> {
    let file = std::fs::OpenOptions::new().write(true).open(path).ok()?;
    file.set_modified(sentinel_time()).ok()?;
    let meta = std::fs::symlink_metadata(path).ok()?;
    Some(FileStamp::from_metadata(&meta))
}

fn check(cancelled: &AtomicBool) -> Result<()> {
    ensure!(
        !cancelled.load(Ordering::Acquire),
        "Reviewed Patcher verification cancelled"
    );
    Ok(())
}
pub(super) fn file_identity(path: &Path, cancelled: &AtomicBool) -> Result<(u64, String)> {
    let mut file = crate::paths::open_regular_read(path)?;
    let meta = file.metadata()?;
    let size = meta.len();
    #[cfg(unix)]
    let (stamp, cacheable) = {
        let stamp = FileStamp::from_metadata(&meta);
        let cacheable = unix_now_sec().is_some_and(|now| stamp.is_cacheable(now));
        if cacheable {
            let cache = IDENTITY_CACHE.get_or_init(Default::default);
            let guard = cache.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(cached) = guard.get(&stamp) {
                return Ok((size, cached.clone()));
            }
        }
        (stamp, cacheable)
    };
    let mut digest = Sha256::new();
    let mut total = 0u64;
    let mut buffer = [0u8; 65536];
    loop {
        check(cancelled)?;
        let read = file.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        total = total
            .checked_add(read as u64)
            .context("Game file size overflow")?;
        ensure!(
            total <= size,
            "Game file changed during strict verification"
        );
        digest.update(&buffer[..read]);
    }
    ensure!(
        total == size,
        "Game file truncated during strict verification"
    );
    let hex = format!("{:x}", digest.finalize());
    #[cfg(unix)]
    if cacheable {
        let after_meta = file.metadata()?;
        if FileStamp::from_metadata(&after_meta) == stamp {
            let cache = IDENTITY_CACHE.get_or_init(Default::default);
            let mut guard = cache.lock().unwrap_or_else(|e| e.into_inner());
            if guard.len() >= 200_000 {
                guard.clear();
            }
            guard.insert(stamp, hex.clone());
        }
    }
    Ok((size, hex))
}
fn manifest(root: &Path, cancelled: &AtomicBool) -> Result<Manifest> {
    let root_metadata = std::fs::symlink_metadata(root)?;
    ensure!(
        root_metadata.is_dir() && !root_metadata.file_type().is_symlink(),
        "Strict Patcher game root must be a real directory"
    );
    let root = root.canonicalize()?;
    let mut pending = vec![root.clone()];
    let mut files = BTreeMap::new();
    let mut names = BTreeSet::new();
    let mut bytes = 0u64;
    while let Some(directory) = pending.pop() {
        check(cancelled)?;
        for entry in std::fs::read_dir(directory)? {
            check(cancelled)?;
            let path = entry?.path();
            let metadata = std::fs::symlink_metadata(&path)?;
            ensure!(
                !metadata.file_type().is_symlink() && (metadata.is_dir() || metadata.is_file()),
                "Strict Patcher game inventory rejects links/special files"
            );
            #[cfg(windows)]
            {
                use std::os::windows::fs::MetadataExt;
                ensure!(
                    metadata.file_attributes() & 0x400 == 0,
                    "Strict Patcher game inventory rejects reparse points"
                );
            }
            let relative = path
                .strip_prefix(&root)?
                .to_str()
                .context("Non-UTF8 game path")?
                .replace('\\', "/");
            ensure!(
                names.len() < 500_000 && names.insert(crate::unicode_case::ordinal_key(&relative)),
                "Strict Patcher game inventory bound or case collision"
            );
            ensure!(
                path.canonicalize()?.starts_with(&root),
                "Strict Patcher game inventory escaped root"
            );
            if metadata.is_dir() {
                pending.push(path);
            } else {
                let identity = file_identity(&path, cancelled)?;
                bytes = bytes
                    .checked_add(identity.0)
                    .context("Game inventory size overflow")?;
                ensure!(
                    bytes <= 256 * 1024 * 1024 * 1024,
                    "Strict Patcher game inventory exceeds 256 GiB"
                );
                files.insert(relative, identity);
            }
        }
    }
    ensure!(!files.is_empty(), "Strict Patcher game inventory is empty");
    Ok(files)
}
fn digest(files: &Manifest) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(files)?)))
}
fn format_findings(logs: &[odypatcher::PatchLog]) -> String {
    logs.iter()
        .filter(|log| log.log_type >= odypatcher::LogType::Warning)
        .take(5)
        .map(|log| {
            let single = log.message.split_whitespace().collect::<Vec<_>>().join(" ");
            let mut end = single.len().min(200);
            while !single.is_char_boundary(end) {
                end -= 1;
            }
            format!("[{:?}] {}", log.log_type, &single[..end])
        })
        .collect::<Vec<_>>()
        .join("; ")
}

pub(super) fn before_with_manifest(
    base: &Path,
    load_logs: &[odypatcher::PatchLog],
    files: Manifest,
) -> Result<Before> {
    ensure!(
        load_logs
            .iter()
            .all(|log| log.log_type < odypatcher::LogType::Warning),
        "Reviewed native Patcher parser reported a warning or error: {}",
        format_findings(load_logs)
    );
    for name in ["installlog.txt", "installlog.rtf"] {
        ensure!(
            matches!(std::fs::symlink_metadata(base.join(name)), Err(error) if error.kind() == std::io::ErrorKind::NotFound),
            "Reviewed native Patcher requires fresh absent logs"
        );
    }
    ensure!(!files.is_empty(), "Strict Patcher game inventory is empty");
    Ok(Before { files })
}

pub(super) fn before(
    base: &Path,
    game: &Path,
    load_logs: &[odypatcher::PatchLog],
    cancelled: &AtomicBool,
) -> Result<Before> {
    before_with_manifest(base, load_logs, manifest(game, cancelled)?)
}

pub(super) fn finish_with_manifest(
    before: Before,
    base: &Path,
    report: &odypatcher::RunReport,
    logs: &[odypatcher::PatchLog],
    after: Manifest,
    cancelled: &AtomicBool,
) -> Result<Value> {
    check(cancelled)?;
    ensure!(
        report.errors == 0
            && report.warnings == 0
            && report.patches_failed == 0
            && logs
                .iter()
                .all(|log| log.log_type < odypatcher::LogType::Warning),
        "Reviewed native Patcher requires zero warnings, errors and failed operations (errors={}, warnings={}, failed={}): {}",
        report.errors,
        report.warnings,
        report.patches_failed,
        format_findings(logs)
    );
    let marker = logs
        .iter()
        .find(|log| {
            log.log_type == odypatcher::LogType::Note
                && log
                    .message
                    .starts_with("Successfully completed installation. Processed ")
        })
        .context("Reviewed native Patcher did not emit its native success marker")?;
    let log_path = base.join("installlog.txt");
    let file = crate::paths::open_regular_read(&log_path)?;
    ensure!(
        file.metadata()?.len() <= 8 * 1024 * 1024,
        "Reviewed native Patcher log exceeds 8 MiB"
    );
    let mut bytes = Vec::new();
    file.take(8 * 1024 * 1024 + 1).read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() <= 8 * 1024 * 1024,
        "Reviewed native Patcher log grew beyond bound"
    );
    let text = std::str::from_utf8(&bytes).context("Reviewed native Patcher log is not UTF-8")?;
    ensure!(
        text.contains(&marker.message),
        "Reviewed native Patcher real log lacks native success marker"
    );
    ensure!(!after.is_empty(), "Strict Patcher game inventory is empty");
    let added = after
        .keys()
        .filter(|key| !before.files.contains_key(*key))
        .count();
    let removed = before
        .files
        .keys()
        .filter(|key| !after.contains_key(*key))
        .count();
    let changed = after
        .iter()
        .filter(|(key, value)| before.files.get(*key).is_some_and(|old| old != *value))
        .count();
    ensure!(
        added + removed + changed > 0 || report.patches_completed > 0,
        "Reviewed native Patcher made no actual game file changes"
    );
    Ok(
        json!({"Contract":"native-zero-warnings-changed-game-v1", "BeforeManifestSha256":digest(&before.files)?, "AfterManifestSha256":digest(&after)?, "Added":added,"Removed":removed,"Changed":changed,"LogSha256":format!("{:x}",Sha256::digest(&bytes)),"LogBytes":bytes.len(),"Configured":report.patches_configured,"Completed":report.patches_completed,"Skipped":report.patches_skipped,"Failed":report.patches_failed,"Warnings":report.warnings,"Errors":report.errors}),
    )
}

pub(super) fn finish(
    before: Before,
    base: &Path,
    game: &Path,
    report: &odypatcher::RunReport,
    logs: &[odypatcher::PatchLog],
    cancelled: &AtomicBool,
) -> Result<Value> {
    let after = manifest(game, cancelled)?;
    finish_with_manifest(before, base, report, logs, after, cancelled)
}
