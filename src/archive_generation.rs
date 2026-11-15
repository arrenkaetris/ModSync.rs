//! Local archive inference shared by guide conversion and desktop callers.
pub mod archive_map;
pub mod duplicate_cleanup;
pub(crate) mod external_patcher_source;
mod merge;
pub mod resolved;
pub mod reviewed_manual;
pub(crate) mod reviewed_master;
pub(crate) mod source_plan_namespace;
pub(crate) mod source_plan_patcher;
use crate::{Component, Guide, Instruction, archive};
use anyhow::{Context, Result, ensure};
pub use archive_map::ArchiveMap;
use serde::Serialize;
use std::{
    collections::BTreeMap,
    fs,
    io::Read,
    path::{Path, PathBuf},
    sync::atomic::{AtomicBool, Ordering},
    time::SystemTime,
};

#[derive(Debug, Serialize)]
#[serde(rename_all = "PascalCase")]
pub struct GenerationResult {
    pub component_guid: String,
    pub component_name: String,
    pub success: bool,
    pub instructions_generated: usize,
    pub skip_reason: String,
}

struct Candidate {
    path: PathBuf,
    modified: SystemTime,
    rejection: Option<String>,
}

/// A top-level archive name that generated Sources can name exactly. `[` and `]` are
/// ordinary characters: install escapes them in a Source, so they never form a
/// character class. `*` and `?` stay wildcards in a Source and no Windows file can
/// carry them, so such a name is refused here, for that archive alone.
fn vet_archive_name(name: &std::ffi::OsStr) -> Result<()> {
    let name = name.to_str().context("Archive filename is not UTF-8")?;
    ensure!(
        !name.contains(['*', '?']),
        "Archive filename contains a wildcard character (* or ?) that a Source would read as a pattern: {name}"
    );
    ensure!(
        name.len() <= 255 && !name.contains(['/', '\\']) && !name.chars().any(char::is_control),
        "Unsafe local archive filename"
    );
    ensure!(
        crate::paths::literal_relative(name)?.components().count() == 1,
        "Unsafe local archive filename"
    );
    Ok(())
}

fn ensure_generic_archive_inference(component: &Component) -> Result<()> {
    ensure!(
        !source_plan_patcher::has_owner(&component.guid)?
            && !source_plan_patcher::contains_native(component)
            && !source_plan_namespace::has_owner(&component.guid)?
            && !source_plan_namespace::contains_native(component)
            && !reviewed_master::contains_resolved(component)
            && !duplicate_cleanup::contains(component),
        "Mapped source-plan and resolved-master owners require their compiled binding; generic local archive inference is forbidden"
    );
    Ok(())
}

/// Fill instruction-free components from matching top-level downloads. Reports retain
/// failures; an unsuccessful component is left unchanged and inputs are never deleted.
pub fn generate_local(guide: &mut Guide, source: &Path) -> Result<Vec<GenerationResult>> {
    generate_local_with_cancel(guide, source, None, &AtomicBool::new(false))
}

/// Cancellable local inference. No partial guide edits are published on cancellation.
/// A component whose link appears in `archive_map` uses exactly the mapped archive(s);
/// all other components keep filename matching.
pub fn generate_local_with_cancel(
    guide: &mut Guide,
    source: &Path,
    archive_map: Option<&ArchiveMap>,
    cancelled: &AtomicBool,
) -> Result<Vec<GenerationResult>> {
    let check = || -> Result<()> {
        ensure!(
            !cancelled.load(Ordering::Acquire),
            "Local archive inference cancelled"
        );
        Ok(())
    };
    check()?;
    let source = resolved::local_root(source)?;
    let mut archives = Vec::new();
    for (index, entry) in fs::read_dir(&source)?.enumerate() {
        check()?;
        ensure!(
            index < 100_000,
            "Local inference directory exceeds 100000 entries"
        );
        let entry = entry?;
        if entry.file_type()?.is_file()
            && matches!(
                entry
                    .path()
                    .extension()
                    .and_then(|e| e.to_str())
                    .map(str::to_ascii_lowercase)
                    .as_deref(),
                Some("zip" | "rar" | "7z" | "exe")
            )
        {
            let path = entry.path();
            let candidate = vet_archive_name(&entry.file_name())
                .and_then(|()| {
                    let handle = crate::paths::open_regular_read(&path)?;
                    Ok(handle.metadata()?.modified()?)
                })
                .map_or_else(
                    |error| (SystemTime::UNIX_EPOCH, Some(format!("{error:#}"))),
                    |modified| (modified, None),
                );
            archives.push(Candidate {
                path,
                modified: candidate.0,
                rejection: candidate.1,
            });
        }
    }
    archives.sort_by_key(|candidate| {
        match candidate
            .path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("")
            .to_ascii_lowercase()
            .as_str()
        {
            "zip" => 0,
            "rar" => 1,
            "7z" => 2,
            _ => 3,
        }
    });
    check()?;
    let mut candidate = guide.clone();
    let mut results = Vec::new();
    for original in &mut candidate.components {
        check()?;
        let mut component = original.clone();
        let mut report = GenerationResult {
            component_guid: component.guid.clone(),
            component_name: component.name.clone(),
            success: false,
            instructions_generated: 0,
            skip_reason: String::new(),
        };
        let outcome = (|| -> Result<()> {
            ensure!(
                component.instructions.is_empty(),
                "Component already has instructions"
            );
            ensure_generic_archive_inference(&component)?;
            ensure!(
                !component.resource_registry.is_empty(),
                "No mod links available"
            );
            let mapped = mapped_archives(archive_map, &component, &source)?;
            let mapped_used = !mapped.is_empty();
            let selected = if mapped_used {
                mapped
            } else {
                let link = component.resource_registry.keys().next().unwrap();
                let term = search_term(link, &component.name)?;
                let normalized = normalize(&term);
                let matching = archives
                    .iter()
                    .filter_map(|candidate| {
                        let name = normalize(candidate.path.file_stem()?.to_str()?);
                        let score = if name == normalized {
                            100
                        } else if name.contains(&normalized) {
                            50
                        } else if normalized.contains(&name) {
                            25
                        } else {
                            0
                        };
                        (score > 0).then_some((score, candidate.modified, candidate))
                    })
                    .reduce(|best, candidate| {
                        if (candidate.0, candidate.1) > (best.0, best.1) {
                            candidate
                        } else {
                            best
                        }
                    })
                    .with_context(|| format!("No matching archive found for '{term}'"))?
                    .2;
                if let Some(reason) = &matching.rejection {
                    anyhow::bail!(
                        "Best matching archive '{}' skipped: {reason}",
                        matching
                            .path
                            .file_name()
                            .unwrap_or_default()
                            .to_string_lossy()
                    );
                }
                vec![matching.path.clone()]
            };
            let filenames = selected
                .iter()
                .map(|path| {
                    path.file_name()
                        .and_then(|name| name.to_str())
                        .map(str::to_owned)
                        .context("Archive filename is not UTF-8")
                })
                .collect::<Result<Vec<_>>>()?;
            if resolved::bind_movie_archives(
                &mut component,
                &filenames,
                &source,
                &archive::Options::default(),
                cancelled,
            )? {
                component
                    .metadata
                    .insert("IsDownloaded".into(), true.into());
                return Ok(());
            }
            for path in &selected {
                let detail = if mapped_used {
                    format!(
                        " in mapped archive '{}'",
                        path.file_name().unwrap_or_default().to_string_lossy()
                    )
                } else {
                    String::new()
                };
                ensure!(
                    generate_from_archive(
                        &mut component,
                        path,
                        &archive::Options::default(),
                        cancelled
                    )
                    .with_context(|| {
                        format!(
                            "Failed to process archive '{}'",
                            path.file_name().unwrap_or_default().to_string_lossy()
                        )
                    })?,
                    "No supported game files or patcher data found{detail}"
                );
            }
            component
                .metadata
                .insert("IsDownloaded".into(), true.into());
            Ok(())
        })();
        check()?;
        match outcome {
            Ok(()) => {
                report.success = true;
                report.instructions_generated = component.instructions.len();
                *original = component;
            }
            Err(error) => report.skip_reason = format!("{error:#}"),
        }
        results.push(report);
    }
    check()?;
    *guide = candidate;
    Ok(results)
}

/// Archives the operator mapped to any of the component's links, in link order.
/// A mapped name that cannot be used is an error for this component; it never falls
/// back to filename matching.
fn mapped_archives(
    archive_map: Option<&ArchiveMap>,
    component: &Component,
    source: &Path,
) -> Result<Vec<PathBuf>> {
    let Some(archive_map) = archive_map else {
        return Ok(Vec::new());
    };
    let mut paths: Vec<PathBuf> = Vec::new();
    for link in component.resource_registry.keys() {
        for name in archive_map.lookup(link).unwrap_or_default() {
            vet_archive_name(std::ffi::OsStr::new(name)).with_context(|| {
                format!("Mapped archive '{name}' for link '{link}' is unusable")
            })?;
            let path = source.join(name);
            ensure!(
                fs::symlink_metadata(&path).is_ok_and(|metadata| metadata.is_file()),
                "Mapped archive '{name}' for link '{link}' was not found in the source directory"
            );
            if !paths.contains(&path) {
                paths.push(path);
            }
        }
    }
    Ok(paths)
}

fn normalize(text: &str) -> String {
    text.to_lowercase().replace(['-', '_', ' '], "")
}

fn search_term(link: &str, fallback: &str) -> Result<String> {
    let mut term = if link.contains("://") {
        let url = reqwest::Url::parse(link)?;
        let segment = url
            .path()
            .trim_end_matches('/')
            .rsplit('/')
            .next()
            .unwrap_or("");
        match segment.split_once('-') {
            Some((number, name))
                if !number.is_empty() && number.chars().all(|c| c.is_ascii_digit()) =>
            {
                name.to_owned()
            }
            _ => segment.to_owned(),
        }
    } else {
        link.rsplit(['/', '\\']).next().unwrap_or("").to_owned()
    };
    if let Some((stem, _)) = term.rsplit_once('.') {
        term = stem.to_owned();
    }
    if term.trim().is_empty() {
        term = fallback.to_owned();
    }
    Ok(term)
}

/// Infer or augment a component's instructions without writing into the mod/game trees.
/// The existing streaming archive decoder checks integrity and stages into scratch.
pub fn generate_from_archive(
    component: &mut Component,
    path: &Path,
    options: &archive::Options,
    cancelled: &AtomicBool,
) -> Result<bool> {
    ensure_generic_archive_inference(component)?;
    ensure!(
        !cancelled.load(Ordering::Relaxed),
        "Archive operation cancelled"
    );
    ensure!(path.is_file(), "Archive does not exist: {}", path.display());
    let filename = path
        .file_name()
        .and_then(|v| v.to_str())
        .context("Archive filename is not UTF-8")?;
    vet_archive_name(path.file_name().unwrap_or_default())?;
    let extension = path
        .extension()
        .and_then(|v| v.to_str())
        .context("Archive has no extension")?;
    let extracted = filename.replace(&format!(".{extension}"), "");
    let author = component.author.to_lowercase();
    let dedupe = component
        .name
        .eq_ignore_ascii_case("Remove Duplicate TGA/TPC")
        || (author.contains("flachzangen") && author.contains("arrenkaetris"))
        || component.resource_registry.keys().any(|link| {
            let link = link.to_lowercase();
            link.contains("nexusmods.com/kotor/mods/1384") || link.contains("pastebin.com/6wcn122s")
        });
    if dedupe {
        add_step(component, instruction("DelDuplicate", vec![], "", ".tpc"));
        return Ok(true);
    }
    let entries = match archive::unpack(path, path, options, cancelled) {
        Ok(entries) => entries,
        Err(_) if extension.eq_ignore_ascii_case("exe") && !cancelled.load(Ordering::Relaxed) => {
            // C# treats an EXE that cannot be opened as an archive as an
            // executable installer. Inference only records the step; the shared
            // engine still requires explicit external-program trust to run it.
            if add_step(
                component,
                instruction(
                    "Execute",
                    vec![format!("<<modDirectory>>\\{filename}")],
                    "",
                    "",
                ),
            ) {
                component
                    .metadata
                    .insert("InstallationMethod".into(), "Executable Installer".into());
            }
            return Ok(true);
        }
        Err(error) => return Err(error),
    };
    ensure!(
        entries.len() <= 100_000,
        "Archive inference exceeds 100000 entries"
    );
    let paths: Vec<_> = entries
        .iter()
        .map(|e| e.path.to_string_lossy().replace('\\', "/"))
        .collect();
    let mut patch_data = false;
    let mut changes = false;
    let mut namespace_entry = None;
    let mut patcher_path = String::new();
    let mut changes_entry = None;
    let mut flat = false;
    let mut folders = Vec::new();
    let mut loose = false;
    let mut loose_movies = false;
    for (index, entry) in paths.iter().enumerate() {
        ensure!(
            !cancelled.load(Ordering::Acquire),
            "Archive operation cancelled"
        );
        let parts: Vec<_> = entry.split('/').collect();
        let name = parts.last().unwrap();
        if let Some(patch_index) = parts
            .iter()
            .position(|s| s.eq_ignore_ascii_case("tslpatchdata"))
        {
            patch_data = true;
            if name.eq_ignore_ascii_case("namespaces.ini") {
                // Keep the namespace document and its owning installer tree bound
                // together. A later compatibility installer must not steal the root.
                if namespace_entry.is_none() {
                    namespace_entry = Some(index);
                    patcher_path = parts[..patch_index].join("/");
                }
            } else if name.eq_ignore_ascii_case("changes.ini") {
                changes = true;
                if namespace_entry.is_none() && changes_entry.is_none() {
                    patcher_path = parts[..patch_index].join("/");
                }
                changes_entry.get_or_insert(index);
            }
        } else if game_file(entry) {
            loose = true;
            loose_movies |= name.to_ascii_lowercase().ends_with(".bik");
            if parts.len() == 1 {
                flat = true;
            } else if !folders.contains(&parts[0]) {
                folders.push(parts[0]);
            }
        }
    }
    ensure!(
        !loose_movies,
        "Loose movie payload requires an explicit guide destination and verified movie archive binding"
    );
    if !patch_data && !loose {
        return Ok(false);
    }
    // Stage the model too: namespace decode failures must not publish a half-generated guide.
    let mut generated = component.clone();
    add_step(
        &mut generated,
        instruction(
            "Extract",
            vec![format!("<<modDirectory>>\\{filename}")],
            "",
            "",
        ),
    );
    let patcher_root = if patcher_path.is_empty() {
        extracted.clone()
    } else {
        format!("{extracted}/{patcher_path}")
    };
    // Installer executables sit beside tslpatchdata, not inside it. Never
    // manufacture an executable from an option name or a conventional filename.
    let executable = paths
        .iter()
        .find(|entry| {
            let (directory, name) = entry.rsplit_once('/').unwrap_or(("", entry));
            directory.eq_ignore_ascii_case(&patcher_path)
                && name.to_ascii_lowercase().ends_with(".exe")
                && ![
                    "nwnnsscomp.exe",
                    "nwnnsscomp64.exe",
                    "erf.exe",
                    "rim.exe",
                    "2dahelper.exe",
                    "tlkhelper.exe",
                    "unins000.exe",
                    "uninstall.exe",
                ]
                .iter()
                .any(|excluded| name.eq_ignore_ascii_case(excluded))
        })
        .map(|entry| entry.rsplit('/').next().unwrap());
    ensure!(
        !(namespace_entry.is_some() || changes) || executable.is_some(),
        "Archive patcher tree has no identifiable sibling installer executable"
    );
    if let Some(index) = namespace_entry {
        let mut file = crate::paths::open_regular_read(entries[index].file.path())?;
        ensure!(
            file.metadata()?.len() <= 1024 * 1024,
            "Namespace INI exceeds one MiB"
        );
        let mut bytes = Vec::new();
        let mut chunk = [0u8; 16 * 1024];
        loop {
            ensure!(
                !cancelled.load(Ordering::Acquire),
                "Archive operation cancelled"
            );
            let count = file.read(&mut chunk)?;
            if count == 0 {
                break;
            }
            ensure!(
                bytes.len() + count <= 1024 * 1024,
                "Namespace INI exceeds one MiB"
            );
            bytes.extend_from_slice(&chunk[..count]);
        }
        let namespaces = parse_namespaces(&decode_ini_text(&bytes), cancelled)?;
        if let Some(values) = namespaces.get("namespaces") {
            let mut ids = Vec::new();
            for (index, (_, namespace)) in values.iter().enumerate() {
                ensure!(
                    !cancelled.load(Ordering::Acquire),
                    "Archive operation cancelled"
                );
                ensure!(
                    generated.options.len() < 4096,
                    "Archive inference exceeds 4096 options"
                );
                if let Some(data) = namespaces.get(&namespace.to_lowercase()) {
                    let field = |name: &str| {
                        data.iter()
                            .find(|(k, _)| k == name)
                            .map(|(_, v)| v.as_str())
                    };
                    let name = field("name").unwrap_or(namespace);
                    let description = field("description").unwrap_or("");
                    let step = instruction(
                        "Patcher",
                        vec![format!(
                            "<<modDirectory>>\\{patcher_root}\\{}",
                            executable.context("Namespace installer is missing")?
                        )],
                        "<<gameDirectory>>",
                        &index.to_string(),
                    );
                    ids.push(add_option(&mut generated, name, description, step));
                }
            }
            add_choose(&mut generated, ids);
        }
        merge::consolidate(&mut generated);
    } else if changes {
        add_step(
            &mut generated,
            instruction(
                "Patcher",
                vec![format!(
                    "<<modDirectory>>\\{patcher_root}\\{}",
                    executable.context("Patcher installer is missing")?
                )],
                "<<gameDirectory>>",
                "",
            ),
        );
    }
    let patch_top = patcher_path.split('/').next().unwrap_or("");
    let folders: Vec<_> = folders
        .into_iter()
        .filter(|f| {
            !f.eq_ignore_ascii_case("tslpatchdata")
                && (patcher_path.is_empty() || !f.eq_ignore_ascii_case(patch_top))
        })
        .collect();
    if loose {
        if folders.len() > 1 {
            let mut ids = Vec::new();
            for folder in folders {
                ensure!(
                    !cancelled.load(Ordering::Acquire),
                    "Archive operation cancelled"
                );
                ensure!(
                    generated.options.len() < 4096,
                    "Archive inference exceeds 4096 options"
                );
                let source = format!("<<modDirectory>>\\{extracted}\\{folder}\\*");
                if merge::folder_covered(&generated, &source) {
                    continue;
                }
                let step = instruction("Move", vec![source], "<<gameDirectory>>\\Override", "");
                ids.push(add_option(
                    &mut generated,
                    folder,
                    &format!("Install files from {folder} folder"),
                    step,
                ));
            }
            add_choose(&mut generated, ids);
        } else if let Some(folder) = folders.first() {
            add_step(
                &mut generated,
                instruction(
                    "Move",
                    vec![format!("<<modDirectory>>\\{extracted}\\{folder}\\*")],
                    "<<gameDirectory>>\\Override",
                    "",
                ),
            );
        } else if flat {
            add_step(
                &mut generated,
                instruction(
                    "Move",
                    vec![format!("<<modDirectory>>\\{extracted}\\*")],
                    "<<gameDirectory>>\\Override",
                    "",
                ),
            );
        }
    }
    generated.metadata.insert(
        "InstallationMethod".into(),
        (match (patch_data, loose) {
            (true, true) => "Hybrid (TSLPatcher + Loose Files)",
            (true, false) => "TSLPatcher",
            _ => "Loose-File Mod",
        })
        .into(),
    );
    ensure!(
        generated.options.len() <= 4096 && generated.instructions.len() <= 16384,
        "Archive inference model exceeds bounds"
    );
    ensure!(
        !cancelled.load(Ordering::Acquire),
        "Archive operation cancelled"
    );
    merge::consolidate(&mut generated);
    ensure!(
        !cancelled.load(Ordering::Acquire),
        "Archive operation cancelled"
    );
    *component = generated;
    Ok(true)
}

fn add_step(component: &mut Component, step: Instruction) -> bool {
    if (step.action == "Move"
        && step
            .source
            .iter()
            .any(|s| merge::folder_covered(component, s)))
        || component
            .instructions
            .iter()
            .any(|existing| merge::equivalent(existing, &step))
    {
        return false;
    }
    component.instructions.push(step);
    true
}

fn instruction(
    action: &str,
    source: Vec<String>,
    destination: &str,
    arguments: &str,
) -> Instruction {
    Instruction {
        guid: String::new(),
        parent: String::new(),
        action: action.into(),
        source,
        destination: destination.into(),
        arguments: arguments.into(),
        overwrite: true,
        dependencies: vec![],
        restrictions: vec![],
    }
}

fn add_option(
    component: &mut Component,
    name: &str,
    description: &str,
    step: Instruction,
) -> String {
    let existing = component
        .options
        .iter()
        .find(|o| o.instructions.len() == 1 && merge::equivalent(&o.instructions[0], &step));
    if let Some(existing) = existing {
        // C# writes `Guid.ToString()`, which the engine's Choose match requires.
        crate::guid::option_text(&existing.guid)
    } else {
        let id = crate::markdown::generated_id(
            &format!("{}:archive:{name}", component.guid),
            component.options.len(),
        );
        component.options.push(Component {
            guid: id.clone(),
            name: name.into(),
            description: description.into(),
            instructions: vec![step],
            ..Default::default()
        });
        id
    }
}

fn add_choose(component: &mut Component, ids: Vec<String>) {
    if ids.is_empty() {
        return;
    }
    if let Some(choose) = component
        .instructions
        .iter_mut()
        .find(|i| i.action == "Choose")
    {
        for id in ids {
            if !choose.source.iter().any(|s| s.eq_ignore_ascii_case(&id)) {
                choose.source.push(id);
            }
        }
    } else {
        component
            .instructions
            .push(instruction("Choose", ids, "", ""));
    }
}

fn game_file(path: &str) -> bool {
    let Some((_, extension)) = path.rsplit_once('.') else {
        return false;
    };
    matches!(
        extension.to_ascii_lowercase().as_str(),
        "2da"
            | "are"
            | "bik"
            | "dds"
            | "dlg"
            | "erf"
            | "git"
            | "gui"
            | "ifo"
            | "mod"
            | "jrl"
            | "lip"
            | "lyt"
            | "mdl"
            | "mdx"
            | "ncs"
            | "pth"
            | "rim"
            | "ssf"
            | "tga"
            | "tlk"
            | "txi"
            | "tpc"
            | "utc"
            | "utd"
            | "ute"
            | "uti"
            | "utm"
            | "utp"
            | "uts"
            | "utw"
            | "vis"
            | "wav"
    )
}

const WINDOWS_1252_HIGH: [char; 32] = [
    '\u{20AC}', '\u{81}', '\u{201A}', '\u{0192}', '\u{201E}', '\u{2026}', '\u{2020}', '\u{2021}',
    '\u{02C6}', '\u{2030}', '\u{0160}', '\u{2039}', '\u{0152}', '\u{8D}', '\u{017D}', '\u{8F}',
    '\u{90}', '\u{2018}', '\u{2019}', '\u{201C}', '\u{201D}', '\u{2022}', '\u{2013}', '\u{2014}',
    '\u{02DC}', '\u{2122}', '\u{0161}', '\u{203A}', '\u{0153}', '\u{9D}', '\u{017E}', '\u{0178}',
];

/// TSLPatcher INI files are usually ANSI (Windows-1252); accept UTF-8 first, then fall back.
fn decode_ini_text(bytes: &[u8]) -> std::borrow::Cow<'_, str> {
    let bytes = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);
    match std::str::from_utf8(bytes) {
        Ok(text) => text.into(),
        Err(_) => bytes
            .iter()
            .map(|&byte| match byte {
                0x80..=0x9F => WINDOWS_1252_HIGH[usize::from(byte - 0x80)],
                _ => char::from(byte),
            })
            .collect::<String>()
            .into(),
    }
}

fn parse_namespaces(
    text: &str,
    cancelled: &AtomicBool,
) -> Result<BTreeMap<String, Vec<(String, String)>>> {
    let mut sections = BTreeMap::<String, Vec<(String, String)>>::new();
    let mut section = None;
    for (index, line) in text
        .trim_start_matches('\u{feff}')
        .lines()
        .map(str::trim)
        .enumerate()
    {
        ensure!(
            !cancelled.load(Ordering::Acquire),
            "Archive operation cancelled"
        );
        ensure!(
            index < 4096 && line.len() <= 16384,
            "Namespace INI exceeds line bounds"
        );
        if line.starts_with('[') && line.ends_with(']') {
            let name = line[1..line.len() - 1].to_lowercase();
            sections.insert(name.clone(), Vec::new());
            section = Some(name);
        } else if let Some(section) = &section {
            let parts: Vec<_> = line.split('=').collect();
            if parts.len() != 2 {
                continue;
            }
            let key = parts[0].trim().to_lowercase();
            let value = parts[1].trim().to_owned();
            let values = sections.get_mut(section).unwrap();
            if let Some((_, old)) = values.iter_mut().find(|(k, _)| k == &key) {
                *old = value;
            } else {
                values.push((key, value));
            }
        }
    }
    Ok(sections)
}
