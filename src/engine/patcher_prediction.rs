//! Native patch bytes projected in private scratch, never in configured roots.
use super::{Content, Engine, Event};
use anyhow::{Context, Result, ensure};
use sha2::{Digest, Sha256};
use std::{
    cell::Cell,
    collections::{BTreeMap, BTreeSet},
    fmt::Write as _,
    fs,
    io::{Read, Write},
    path::{Path, PathBuf},
    sync::{Arc, Weak, atomic::Ordering},
};

const RESERVE: u64 = 2 * 1024 * 1024 * 1024;
const MAX_ENTRIES: usize = 100_000;

enum SourceIdentity {
    Disk {
        path: PathBuf,
        size: u64,
        modified: std::time::SystemTime,
    },
    Scratch {
        file: Weak<tempfile::NamedTempFile>,
    },
}

struct ProjectedFile {
    relative: String,
    source: SourceIdentity,
    size: u64,
    sha256: [u8; 32],
    sha256_hex: String,
    #[cfg(unix)]
    stamp: Option<super::reviewed_patcher::FileStamp>,
}

pub(super) struct PredictionProjection {
    _dir: tempfile::TempDir,
    game: PathBuf,
    files: BTreeMap<String, ProjectedFile>,
    directories: BTreeMap<String, PathBuf>,
}

fn hex_sha256(bytes: &[u8; 32]) -> String {
    let mut out = String::with_capacity(64);
    for byte in bytes {
        let _ = write!(out, "{byte:02x}");
    }
    out
}

fn source_identity(content: &Content) -> Result<SourceIdentity> {
    match content {
        Content::Disk(path) => {
            let meta = fs::metadata(path)?;
            Ok(SourceIdentity::Disk {
                path: path.clone(),
                size: meta.len(),
                modified: meta.modified()?,
            })
        }
        Content::Scratch(arc, _, _) => Ok(SourceIdentity::Scratch {
            file: Arc::downgrade(arc),
        }),
        Content::Unknown => {
            let _ = content.open()?;
            unreachable!("Content::Unknown always errors in open()")
        }
    }
}

fn source_matches(existing: &SourceIdentity, current: &Content) -> Result<bool> {
    match (existing, current) {
        (
            SourceIdentity::Disk {
                path: prev_path,
                size: prev_size,
                modified: prev_modified,
            },
            Content::Disk(curr_path),
        ) if prev_path == curr_path => {
            let meta = fs::metadata(curr_path)?;
            Ok(meta.len() == *prev_size && meta.modified()? == *prev_modified)
        }
        (SourceIdentity::Scratch { file: prev }, Content::Scratch(curr, _, _)) => {
            Ok(prev.upgrade().is_some_and(|arc| Arc::ptr_eq(&arc, curr)))
        }
        _ => Ok(false),
    }
}

#[cfg(unix)]
fn sentinel_time() -> std::time::SystemTime {
    std::time::UNIX_EPOCH + std::time::Duration::from_secs(1)
}

#[cfg(unix)]
fn stamp_sentinel(path: &Path) -> Option<super::reviewed_patcher::FileStamp> {
    let file = fs::OpenOptions::new().write(true).open(path).ok()?;
    file.set_modified(sentinel_time()).ok()?;
    let meta = fs::symlink_metadata(path).ok()?;
    Some(super::reviewed_patcher::FileStamp::from_metadata(&meta))
}

impl Engine {
    pub(super) fn predict_native_patcher(
        &mut self,
        base: &Path,
        destination: &Path,
        arguments: &str,
        contract: Option<&crate::archive_generation::reviewed_manual::NativePatcherContract>,
        emit: &mut impl FnMut(Event),
    ) -> Result<()> {
        ensure!(!self.install, "Native prediction cannot run on live roots");
        self.settings.roots.check(base)?;
        ensure!(
            self.path_policy.key(destination) == self.path_policy.key(&self.settings.roots.game),
            "Exact patch prediction requires the configured game root"
        );
        let configuration = self
            .simulation_configuration(base, arguments)?
            .context("Exact patch prediction needs a selected changes INI")?;
        self.check_simulation_ini(&configuration)?;
        let package = if base
            .file_name()
            .is_some_and(|name| name.eq_ignore_ascii_case("tslpatchdata"))
        {
            base.parent().context("Patch data has no package folder")?
        } else {
            base
        };
        // Archive expansion limits apply to extracted archives, not the entire
        // game projection. Bound this private workspace independently.
        let limit = 16 * 1024 * 1024 * 1024;
        let scratch = self
            .settings
            .archive
            .scratch_dir
            .as_ref()
            .context("No prediction scratch folder")?;
        // Take ownership upfront so any early error/cancellation drops dirty state.
        let mut projection_state = self.prediction_projection.take();

        // Collect desired game files/directories first, keeping all size/entry bounds.
        let mut desired_dirs: BTreeMap<String, PathBuf> = BTreeMap::new();
        for (key, logical) in &self.directories {
            self.check_cancelled()?;
            if let Ok(relative) = logical.strip_prefix(&self.settings.roots.game)
                && !relative.as_os_str().is_empty()
            {
                desired_dirs.insert(key.clone(), relative.to_path_buf());
            }
        }
        let mut desired_files: BTreeMap<String, (String, &Content)> = BTreeMap::new();
        let mut required = 0u64;
        let mut sync_required = 0u64;
        let mut count = 0usize;
        for (key, (logical, content)) in &self.files {
            let in_game = logical.starts_with(&self.settings.roots.game);
            let in_package = logical.starts_with(package);
            if in_game || in_package {
                self.check_cancelled()?;
                count += 1;
                ensure!(count <= MAX_ENTRIES, "Native prediction has too many files");
                let file_len = content.open()?.metadata()?.len();
                let copies = u64::from(in_game) + u64::from(in_package);
                let bytes = file_len
                    .checked_mul(copies)
                    .context("Projection size overflow")?;
                required = required
                    .checked_add(bytes)
                    .context("Projection size overflow")?;
                ensure!(
                    required <= limit,
                    "Native prediction exceeds the configured scratch byte limit"
                );
                if in_package {
                    sync_required = sync_required
                        .checked_add(file_len)
                        .context("Projection size overflow")?;
                }
                if let Ok(relative) = logical.strip_prefix(&self.settings.roots.game) {
                    let relative_slash = relative
                        .to_str()
                        .context("Non-UTF8 game path")?
                        .replace('\\', "/");
                    let reused = if let Some(proj) = projection_state.as_ref()
                        && let Some(prev) = proj.files.get(key)
                        && prev.relative == relative_slash
                        && source_matches(&prev.source, content).unwrap_or(false)
                    {
                        let disk_path = proj.game.join(relative);
                        fs::symlink_metadata(&disk_path).ok().is_some_and(|meta| {
                            !meta.file_type().is_symlink()
                                && meta.is_file()
                                && meta.len() == prev.size
                                && {
                                    #[cfg(unix)]
                                    {
                                        prev.stamp.is_none_or(|stamp| {
                                            stamp
                                                == super::reviewed_patcher::FileStamp::from_metadata(
                                                    &meta,
                                                )
                                        })
                                    }
                                    #[cfg(not(unix))]
                                    {
                                        true
                                    }
                                }
                        })
                    } else {
                        false
                    };
                    if !reused {
                        sync_required = sync_required
                            .checked_add(file_len)
                            .context("Projection size overflow")?;
                    }
                    desired_files.insert(key.clone(), (relative_slash, content));
                }
            }
        }
        ensure!(
            fs2::available_space(scratch)?
                > sync_required.saturating_mul(2).saturating_add(RESERVE),
            "Not enough private scratch space for native patch prediction and its reserve"
        );
        let directory_count = self
            .directories
            .values()
            .filter(|logical| {
                logical.starts_with(&self.settings.roots.game) || logical.starts_with(package)
            })
            .count();
        ensure!(
            count.saturating_add(directory_count) <= MAX_ENTRIES,
            "Native prediction has too many filesystem entries"
        );

        let mods_workspace = tempfile::tempdir_in(scratch)?;
        let mods = mods_workspace.path().join("mod");
        fs::create_dir(&mods)?;
        for logical in self.directories.values() {
            self.check_cancelled()?;
            if let Ok(relative) = logical.strip_prefix(package) {
                fs::create_dir_all(mods.join(relative))?;
            }
        }

        let mut projection = if let Some(mut prev) = projection_state.take() {
            let mut stale_files = Vec::new();
            for (key, projected) in &prev.files {
                match desired_files.get(key) {
                    Some((rel_slash, _)) if rel_slash == &projected.relative => {}
                    _ => stale_files.push((key.clone(), projected.relative.clone())),
                }
            }
            let mut clean = true;
            for (key, rel_slash) in stale_files {
                prev.files.remove(&key);
                let path = prev.game.join(&rel_slash);
                if let Err(error) = fs::remove_file(&path)
                    && error.kind() != std::io::ErrorKind::NotFound
                {
                    clean = false;
                    break;
                }
            }
            if clean {
                let mut stale_dirs: Vec<(String, PathBuf)> = prev
                    .directories
                    .iter()
                    .filter(|(key, rel)| desired_dirs.get(*key) != Some(*rel))
                    .map(|(k, v)| (k.clone(), v.clone()))
                    .collect();
                stale_dirs.sort_by_key(|entry| std::cmp::Reverse(entry.1.components().count()));
                for (key, rel) in stale_dirs {
                    prev.directories.remove(&key);
                    let path = prev.game.join(&rel);
                    if let Err(error) = fs::remove_dir(&path)
                        && error.kind() != std::io::ErrorKind::NotFound
                    {
                        clean = false;
                        break;
                    }
                }
            }
            if clean {
                prev
            } else {
                drop(prev);
                let dir = tempfile::tempdir_in(scratch)?;
                let game = dir.path().join("game");
                fs::create_dir(&game)?;
                PredictionProjection {
                    _dir: dir,
                    game,
                    files: BTreeMap::new(),
                    directories: BTreeMap::new(),
                }
            }
        } else {
            let dir = tempfile::tempdir_in(scratch)?;
            let game = dir.path().join("game");
            fs::create_dir(&game)?;
            PredictionProjection {
                _dir: dir,
                game,
                files: BTreeMap::new(),
                directories: BTreeMap::new(),
            }
        };

        for (key, relative) in &desired_dirs {
            self.check_cancelled()?;
            if projection.directories.get(key) != Some(relative) {
                fs::create_dir_all(projection.game.join(relative))?;
                projection.directories.insert(key.clone(), relative.clone());
            }
        }

        let mut original = BTreeMap::new();
        let mut total = 0u64;
        for (key, (relative_slash, content)) in &desired_files {
            self.check_cancelled()?;
            let game_path = projection.game.join(relative_slash);
            let mut reused = false;
            if let Some(projected) = projection.files.get_mut(key)
                && projected.relative == *relative_slash
                && source_matches(&projected.source, content)?
                && let Ok(meta) = fs::symlink_metadata(&game_path)
                && !meta.file_type().is_symlink()
                && meta.is_file()
                && meta.len() == projected.size
            {
                #[cfg(unix)]
                let stamp_ok = projected.stamp.is_none_or(|stamp| {
                    stamp == super::reviewed_patcher::FileStamp::from_metadata(&meta)
                });
                #[cfg(not(unix))]
                let stamp_ok = true;
                if stamp_ok {
                    total = total
                        .checked_add(projected.size)
                        .context("Projection size overflow")?;
                    ensure!(total <= limit, "Prediction exceeds its byte limit");
                    #[cfg(unix)]
                    if projected.stamp.is_none() {
                        projected.stamp = stamp_sentinel(&game_path);
                    }
                    original.insert(key.clone(), projected.sha256);
                    reused = true;
                }
            }
            if !reused {
                let hash = self.project_patch_content(content, &game_path, &mut total, limit)?;
                let size = fs::symlink_metadata(&game_path)?.len();
                #[cfg(unix)]
                let stamp = stamp_sentinel(&game_path);
                let sha256_hex = hex_sha256(&hash);
                original.insert(key.clone(), hash);
                projection.files.insert(
                    key.clone(),
                    ProjectedFile {
                        relative: relative_slash.clone(),
                        source: source_identity(content)?,
                        size,
                        sha256: hash,
                        sha256_hex,
                        #[cfg(unix)]
                        stamp,
                    },
                );
            }
        }

        for (logical, content) in self.files.values() {
            if let Ok(relative) = logical.strip_prefix(package) {
                self.project_patch_content(content, &mods.join(relative), &mut total, limit)?;
            }
        }
        let game = projection.game.clone();
        let ini = mods.join(configuration.strip_prefix(package)?);
        if let Some(contract) = contract {
            contract.verify_staged(&mods, &self.settings.cancelled)?;
            ensure!(
                arguments.trim().parse::<usize>().ok() == contract.selected_namespace(),
                "Native prediction namespace argument differs from compiled selection"
            );
            contract.verify_selected_configuration(
                &mods,
                arguments.trim().parse::<usize>().ok(),
                &ini,
                &self.settings.cancelled,
            )?;
        }
        let resource_sources = super::source_plan_resources::prepare(
            contract,
            &mods,
            &game,
            &self.settings.cancelled,
        )?;
        super::patcher_prepare::verify_required_game_language(
            contract,
            &game,
            &self.settings.cancelled,
        )?;
        if let Some(receipt) = super::patcher_prepare::prepare_native_ini(
            contract,
            &mods,
            &ini,
            &self.settings.cancelled,
        )? {
            emit(Event {
                component: "Patcher".into(),
                step: 0,
                message: format!("Source-pinned native INI preparation: {receipt}"),
            });
        }
        if contract.is_some_and(|authority| authority.original_program_run().is_some()) {
            super::patcher_prepare::normalize_selected(&mods, &ini, &self.settings.cancelled)?;
        } else {
            super::patcher_prepare::normalize(&mods, &self.settings.cancelled)?;
        }
        super::canonicalize_patcher_layout(&mods)?;
        let mut session = odypatcher::Session::discover(
            mods.to_str()
                .context("Native prediction path is not UTF-8")?,
            contract
                .and_then(|contract| contract.selected_ini_name())
                .unwrap_or("changes.ini"),
            "info.rtf",
        );
        if let Ok(index) = arguments.trim().parse::<usize>() {
            ensure!(
                index < session.namespaces.len().max(1),
                "Native prediction namespace index absent from original map"
            );
            if !session.namespaces.is_empty() {
                session.select_namespace(index);
            }
        }
        ensure!(
            session.blocked_reason().is_none(),
            "Native prediction configuration is blocked"
        );
        let ini = session.ini_path();
        let strict = if contract.is_some_and(|contract| contract.requires_exact_prediction()) {
            contract
                .context("Missing native prediction selection authority")?
                .verify_selected_path(
                    &mods,
                    arguments.trim().parse::<usize>().ok(),
                    &session.ini_path(),
                    &self.settings.cancelled,
                )?;
            ensure!(
                session.blocked_reason().is_none(),
                "Native prediction configuration is blocked"
            );
            let game_meta = fs::symlink_metadata(&game)?;
            ensure!(
                game_meta.is_dir() && !game_meta.file_type().is_symlink(),
                "Strict Patcher game root must be a real directory"
            );
            let mut before_names = BTreeSet::new();
            let mut before_manifest = super::reviewed_patcher::Manifest::new();
            for projected in projection.files.values() {
                ensure!(
                    before_names.len() < 500_000
                        && before_names
                            .insert(crate::unicode_case::ordinal_key(&projected.relative)),
                    "Strict Patcher game inventory bound or case collision"
                );
                before_manifest.insert(
                    projected.relative.clone(),
                    (projected.size, projected.sha256_hex.clone()),
                );
            }
            let before = super::reviewed_patcher::before_with_manifest(
                &mods,
                &session.load_logs,
                before_manifest,
            )?;
            Some((session, before))
        } else {
            None
        };
        let mut installer =
            odypatcher::ModInstaller::new(&mods, &game, &ini, Some(odypatcher::PatchLogger::new()))
                .map_err(|error| anyhow::anyhow!("Prepare native prediction: {error}"))?;
        if let Some(expected) = contract.and_then(|contract| contract.expected_game()) {
            ensure!(
                installer.game == Some(expected),
                "Source-plan native prediction game differs from the actual detected destination game"
            );
        }
        super::companion_selector::adapt(contract, &mut installer)?;
        let tomb_compatibility = super::tomb_shadow_compatibility::adapt(
            contract,
            &mut installer,
            &mods,
            &self.settings.cancelled,
        )?;
        if let Some(contract) = contract {
            super::strict_nss::prepare(
                contract,
                &mods,
                &mut installer,
                self.settings.cancelled.clone(),
            )?;
        }
        installer
            .validate_configured_paths()
            .map_err(|error| anyhow::anyhow!("Unsafe native prediction configuration: {error}"))?;
        super::patcher_prepare::disable_external_compilers(&mut installer)?;
        super::patcher_prepare::preserve_legacy_override_policy(contract, &mut installer)?;
        let space_failed = Cell::new(false);
        let cancelled = || self.settings.cancelled.load(Ordering::Relaxed) || space_failed.get();
        let mut progress = || {
            if fs2::available_space(projection._dir.path()).map_or(true, |bytes| bytes <= RESERVE) {
                space_failed.set(true);
            }
        };
        installer
            .install(Some(&cancelled), Some(&mut progress))
            .map_err(|error| anyhow::anyhow!("Native future patch failed: {error}"))?;
        self.check_cancelled()?;
        ensure!(
            !space_failed.get(),
            "Native prediction exhausted its scratch reserve"
        );
        let report = odypatcher::RunReport::from_logger(&installer.log);
        ensure!(
            !report.completed_with_errors(),
            "Native prediction reported {} errors and {} failed patches",
            report.errors,
            report.patches_failed
        );
        let compatibility = tomb_compatibility
            .map(|prepared| prepared.finish(&mods, &game, &report, &self.settings.cancelled))
            .transpose()?;
        let compiled_nss = contract
            .map(|contract| {
                super::strict_nss::finish(contract, &installer, &self.settings.cancelled)
            })
            .transpose()?
            .unwrap_or_default();
        let resource_evidence = resource_sources
            .map(|prepared| prepared.finish(&report))
            .transpose()?;
        let mut files = BTreeMap::new();
        let mut directories = BTreeMap::new();
        directories.insert(
            self.path_policy.key(&self.settings.roots.game),
            self.settings.roots.game.clone(),
        );
        let mut next_projected_files = BTreeMap::new();
        let mut next_projected_dirs = BTreeMap::new();
        let mut after_manifest = super::reviewed_patcher::Manifest::new();
        let mut after_ordinal_names = BTreeSet::new();
        let game_root = game.canonicalize()?;
        let mut output_bytes = 0u64;
        let mut retained_bytes = 0u64;
        for (index, entry) in walkdir::WalkDir::new(&game)
            .min_depth(1)
            .into_iter()
            .enumerate()
        {
            self.check_cancelled()?;
            ensure!(
                index < MAX_ENTRIES,
                "Native prediction has too many output entries"
            );
            let entry = entry?;
            ensure!(
                !entry.file_type().is_symlink(),
                "Native prediction produced a symlink"
            );
            let raw_relative = entry.path().strip_prefix(&game)?;
            let raw_relative_str = raw_relative
                .to_str()
                .context("Prediction output is not UTF-8")?;
            let relative_slash = raw_relative_str.replace('\\', "/");
            ensure!(
                after_ordinal_names.len() < 500_000
                    && after_ordinal_names
                        .insert(crate::unicode_case::ordinal_key(&relative_slash)),
                "Strict Patcher game inventory bound or case collision"
            );
            ensure!(
                entry.path().canonicalize()?.starts_with(&game_root),
                "Strict Patcher game inventory escaped root"
            );
            let relative = crate::paths::relative(raw_relative_str, false)?;
            let logical = self.settings.roots.game.join(&relative);
            let key = self.path_policy.key(&logical);
            ensure!(
                !files.contains_key(&key) && !directories.contains_key(&key),
                "Case-colliding native prediction output"
            );
            if entry.file_type().is_dir() {
                directories.insert(key.clone(), logical);
                next_projected_dirs.insert(key, relative);
                continue;
            }
            ensure!(
                entry.file_type().is_file(),
                "Native prediction produced a special file"
            );
            let metadata = entry.metadata()?;
            #[cfg(unix)]
            let untouched = projection.files.get(&key).filter(|projected| {
                projected.relative == relative_slash
                    && projected.size == metadata.len()
                    && projected.stamp.is_some_and(|stamp| {
                        stamp == super::reviewed_patcher::FileStamp::from_metadata(&metadata)
                    })
            });
            #[cfg(not(unix))]
            let untouched: Option<&ProjectedFile> = None;

            if let Some(projected) = untouched {
                output_bytes = output_bytes
                    .checked_add(projected.size)
                    .context("Projection size overflow")?;
                ensure!(output_bytes <= limit, "Prediction exceeds its byte limit");
                after_manifest.insert(
                    relative_slash.clone(),
                    (projected.size, projected.sha256_hex.clone()),
                );
                let content = self
                    .files
                    .get(&key)
                    .context("Unchanged predicted file disappeared")?
                    .1
                    .clone();
                files.insert(key.clone(), (logical, content));
                next_projected_files.insert(
                    key,
                    ProjectedFile {
                        relative: relative_slash,
                        source: SourceIdentity::Disk {
                            path: PathBuf::new(),
                            size: 0,
                            modified: std::time::UNIX_EPOCH,
                        },
                        size: projected.size,
                        sha256: projected.sha256,
                        sha256_hex: projected.sha256_hex.clone(),
                        #[cfg(unix)]
                        stamp: projected.stamp,
                    },
                );
            } else {
                let source = Content::Disk(entry.path().into());
                let hash = self.transfer_patch_content(
                    &source,
                    &mut std::io::sink(),
                    &mut output_bytes,
                    limit,
                )?;
                let size = metadata.len();
                let sha256_hex = hex_sha256(&hash);
                after_manifest.insert(relative_slash.clone(), (size, sha256_hex.clone()));
                let content = if original.get(&key) == Some(&hash) {
                    self.files
                        .get(&key)
                        .context("Unchanged predicted file disappeared")?
                        .1
                        .clone()
                } else {
                    let temporary = tempfile::NamedTempFile::new_in(scratch)?;
                    let retained_hash = self.project_patch_content(
                        &source,
                        temporary.path(),
                        &mut retained_bytes,
                        limit,
                    )?;
                    ensure!(
                        retained_hash == hash,
                        "Native prediction output changed while retaining bytes"
                    );
                    Content::Scratch(Arc::new(temporary), None, metadata.modified().ok())
                };
                #[cfg(unix)]
                let stamp = stamp_sentinel(entry.path());
                let next_source = source_identity(&content)?;
                files.insert(key.clone(), (logical, content));
                next_projected_files.insert(
                    key,
                    ProjectedFile {
                        relative: relative_slash,
                        source: next_source,
                        size,
                        sha256: hash,
                        sha256_hex,
                        #[cfg(unix)]
                        stamp,
                    },
                );
            }
        }
        // Fix up untouched SourceIdentity without borrow conflict above
        for (key, projected) in &mut next_projected_files {
            if matches!(
                &projected.source,
                SourceIdentity::Disk { path, size: 0, .. } if path.as_os_str().is_empty()
            ) {
                projected.source = source_identity(
                    &files
                        .get(key)
                        .context("Untouched predicted file missing from files")?
                        .1,
                )?;
            }
        }
        if let Some((session, before)) = strict {
            ensure!(
                session.write_install_log(&installer.log.all_logs).is_some(),
                "Strict native prediction did not write its fresh log"
            );
            let mut receipt = super::reviewed_patcher::finish_with_manifest(
                before,
                &mods,
                &report,
                &installer.log.all_logs,
                after_manifest,
                &self.settings.cancelled,
            )?;
            if let Some(compatibility) = compatibility {
                receipt["Compatibility"] = compatibility;
            }
            if let Some(resources) = resource_evidence {
                receipt["DestinationResourceSources"] = resources;
            }
            if let Some(run) = contract.and_then(|authority| authority.original_program_run()) {
                receipt["OriginalProgramRun"] = run.clone();
            }
            if !compiled_nss.is_empty() {
                receipt["CertifiedNssCompilation"] = serde_json::to_value(compiled_nss)?;
            }
            emit(Event {
                component: "Patcher".into(),
                step: 0,
                message: format!("Strict native prediction outcome: {receipt}"),
            });
        }
        // Publish only after every native output has been validated and retained.
        self.files
            .retain(|_, (path, _)| !path.starts_with(&self.settings.roots.game));
        self.directories
            .retain(|_, path| !path.starts_with(&self.settings.roots.game));
        self.files.extend(files);
        self.directories.extend(directories);
        projection.files = next_projected_files;
        projection.directories = next_projected_dirs;
        self.prediction_projection = Some(projection);
        emit(Event {
            component: "Patcher".into(),
            step: 0,
            message: format!(
                "Native future state: {} completed patches, {} skipped, {} warnings; patched bytes retained in private scratch",
                report.patches_completed, report.patches_skipped, report.warnings
            ),
        });
        Ok(())
    }

    fn project_patch_content(
        &self,
        content: &Content,
        output: &Path,
        total: &mut u64,
        limit: u64,
    ) -> Result<[u8; 32]> {
        if let Some(parent) = output.parent() {
            fs::create_dir_all(parent)?;
        }
        let mut writer = fs::File::create(output)?;
        self.transfer_patch_content(content, &mut writer, total, limit)
    }

    fn transfer_patch_content(
        &self,
        content: &Content,
        writer: &mut impl Write,
        total: &mut u64,
        limit: u64,
    ) -> Result<[u8; 32]> {
        let mut reader = content.open()?;
        let before = reader.metadata()?;
        ensure!(before.is_file(), "Prediction input is not a regular file");
        let expected = total
            .checked_add(before.len())
            .context("Projection size overflow")?;
        ensure!(expected <= limit, "Prediction exceeds its byte limit");
        let mut hash = Sha256::new();
        let mut bytes = 0u64;
        let mut buffer = [0u8; 65536];
        loop {
            self.check_cancelled()?;
            let count = reader.read(&mut buffer)?;
            if count == 0 {
                break;
            }
            bytes = bytes
                .checked_add(count as u64)
                .context("Projection size overflow")?;
            ensure!(bytes <= before.len(), "Prediction input grew while reading");
            writer.write_all(&buffer[..count])?;
            hash.update(&buffer[..count]);
        }
        let after = reader.metadata()?;
        ensure!(
            bytes == before.len()
                && after.len() == before.len()
                && after.modified()? == before.modified()?,
            "Prediction input changed while reading"
        );
        *total = expected;
        Ok(hash.finalize().into())
    }
}
