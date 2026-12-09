//! Embedded and dynamic archive metadata index mapping download URLs and checksums.
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
    sync::{OnceLock, RwLock},
};

fn default_true() -> bool {
    true
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct CatalogEntry {
    pub sha256: String,
    pub bytes: u64,
    pub name: String,
    pub info_hash: String,
    pub magnet: String,
    pub torrent_info: String,
    #[serde(default)]
    pub urls: Vec<String>,
    #[serde(default)]
    pub url_hashes: Vec<String>,
    #[serde(default = "default_true")]
    pub primary: bool,
    #[serde(default)]
    pub encrypted: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub file_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub uploaded_at: Option<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Catalog {
    pub schema: u32,
    pub piece_length: u32,
    pub entries: Vec<CatalogEntry>,
}

struct CatalogIndex {
    catalog: Catalog,
    by_sha256: HashMap<String, usize>,
    by_info_hash: HashMap<String, usize>,
    by_canonical_url: HashMap<String, Vec<usize>>,
    by_url_hash: HashMap<String, Vec<usize>>,
    by_deadlystream_id: HashMap<String, Vec<usize>>,
    by_mega_bare_url: HashMap<String, Vec<usize>>,
}

struct DynamicState {
    index: CatalogIndex,
    loaded_dirs: HashSet<PathBuf>,
    epoch: u64,
    persisted_epochs: HashMap<PathBuf, u64>,
}

static BUILTIN_INDEX: OnceLock<CatalogIndex> = OnceLock::new();
static DYNAMIC_INDEX: OnceLock<RwLock<DynamicState>> = OnceLock::new();

const LOCAL_INDEX_FILENAME: &str = "resource_index_local.json";
const MEGA_FRAGMENT_SEGMENT: &str = "/modsync-fragment/";

fn should_strip_www(host: &str) -> bool {
    matches!(
        host,
        "www.deadlystream.com" | "www.nexusmods.com" | "www.moddb.com" | "www.gamefront.com"
    )
}

fn is_mega_host(host: &str) -> bool {
    host == "mega.nz" || host == "mega.co.nz"
}

fn mega_bare_from_url(url: &str) -> Option<String> {
    let parsed = reqwest::Url::parse(url.trim()).ok()?;
    let host = parsed.host_str()?.to_ascii_lowercase();
    if !is_mega_host(&host) {
        return None;
    }
    let path = parsed.path().trim_end_matches('/');
    if path.is_empty() {
        return None;
    }
    if let Some((prefix, digest)) = path.rsplit_once(MEGA_FRAGMENT_SEGMENT)
        && !prefix.is_empty()
        && digest.len() == 16
        && digest.bytes().all(|b| b.is_ascii_hexdigit())
    {
        return Some(format!("https://{host}{prefix}"));
    }
    if parsed.fragment().is_some_and(|f| !f.is_empty()) {
        return Some(format!("https://{host}{path}"));
    }
    None
}

fn is_single_file_url(canon: &str) -> bool {
    let Ok(parsed) = reqwest::Url::parse(canon) else {
        return true;
    };
    let Some(host) = parsed.host_str().map(str::to_ascii_lowercase) else {
        return true;
    };
    if host == "nexusmods.com" || host.ends_with(".nexusmods.com") {
        return parsed
            .query_pairs()
            .any(|(k, _)| k.eq_ignore_ascii_case("file_id"));
    }
    if host == "deadlystream.com" || host.ends_with(".deadlystream.com") {
        let is_bare_file_page = deadlystream_file_id(canon).is_some() && parsed.query().is_none();
        return !is_bare_file_page;
    }
    true
}

pub fn canonical_url(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.len() >= 6
        && trimmed[..6].eq_ignore_ascii_case("nxm://")
        && let Ok(crate::protocol::Link::Nxm {
            game_domain,
            mod_id,
            file_id,
            ..
        }) = crate::protocol::parse(trimmed)
    {
        return format!(
            "https://nexusmods.com/{}/mods/{}?file_id={}",
            game_domain.to_ascii_lowercase(),
            mod_id,
            file_id
        );
    }
    let Ok(mut parsed) = reqwest::Url::parse(trimmed) else {
        return trimmed.trim_end_matches('/').to_owned();
    };
    let raw_fragment = parsed.fragment().map(str::to_owned);
    parsed.set_fragment(None);
    if parsed.scheme().eq_ignore_ascii_case("http") {
        let _ = parsed.set_scheme("https");
    }
    let host = parsed.host_str().map(str::to_ascii_lowercase);
    if let Some(ref host) = host {
        let stripped = host
            .strip_prefix("www.")
            .filter(|_| should_strip_www(host))
            .unwrap_or(host.as_str())
            .to_owned();
        let _ = parsed.set_host(Some(&stripped));
        if is_mega_host(&stripped) {
            if let Some(fragment) = raw_fragment.as_deref().filter(|f| !f.is_empty()) {
                let frag_digest = &sha256_hex(fragment)[..16];
                if parsed.path().trim_matches('/').is_empty() {
                    parsed.set_path(&format!("{MEGA_FRAGMENT_SEGMENT}{frag_digest}"));
                } else {
                    let base_path = parsed.path().trim_end_matches('/');
                    parsed.set_path(&format!("{base_path}{MEGA_FRAGMENT_SEGMENT}{frag_digest}"));
                }
                parsed.set_query(None);
            }
        } else if stripped == "nexusmods.com" || stripped.ends_with(".nexusmods.com") {
            let clean_path = parsed.path().trim_end_matches('/').to_owned();
            if !clean_path.is_empty() {
                parsed.set_path(&clean_path);
            }
            if parsed.query().is_some() {
                let mut kept: Vec<(String, String)> = parsed
                    .query_pairs()
                    .filter(|(k, v)| {
                        !(k.eq_ignore_ascii_case("tab")
                            || k.eq_ignore_ascii_case("nmm")
                            || (k.is_empty() && v.is_empty()))
                    })
                    .map(|(k, v)| (k.into_owned(), v.into_owned()))
                    .collect();
                kept.sort();
                if kept.is_empty() {
                    parsed.set_query(None);
                } else {
                    let mut pairs = parsed.query_pairs_mut();
                    pairs.clear();
                    for (k, v) in kept {
                        pairs.append_pair(&k, &v);
                    }
                }
            }
        } else if stripped == "deadlystream.com" || stripped.ends_with(".deadlystream.com") {
            let clean_path = parsed.path().trim_end_matches('/').to_owned();
            if !clean_path.is_empty() {
                parsed.set_path(&clean_path);
            }
            if parsed.query().is_some() {
                let mut kept: Vec<(String, String)> = parsed
                    .query_pairs()
                    .filter(|(k, v)| !(k.is_empty() && v.is_empty()))
                    .map(|(k, v)| (k.into_owned(), v.into_owned()))
                    .collect();
                kept.sort();
                if kept.is_empty() {
                    parsed.set_query(None);
                } else {
                    let mut pairs = parsed.query_pairs_mut();
                    pairs.clear();
                    for (k, v) in kept {
                        pairs.append_pair(&k, &v);
                    }
                }
            }
        }
    }
    let mut text = parsed.to_string();
    if parsed.query().is_none() && text.ends_with('/') {
        text.pop();
    }
    text
}

fn sha256_hex(input: &str) -> String {
    format!("{:x}", Sha256::digest(input.as_bytes()))
}

fn has_explicit_version_selector(parsed: &reqwest::Url) -> bool {
    parsed.query_pairs().any(|(k, v)| {
        !v.trim().is_empty()
            && (k.eq_ignore_ascii_case("r")
                || k.eq_ignore_ascii_case("changelog")
                || k.eq_ignore_ascii_case("file_id"))
    })
}

fn deadlystream_file_id(url: &str) -> Option<String> {
    let parsed = reqwest::Url::parse(url.trim()).ok()?;
    let host = parsed.host_str()?.to_ascii_lowercase();
    if host != "deadlystream.com" && !host.ends_with(".deadlystream.com") {
        return None;
    }
    if has_explicit_version_selector(&parsed) {
        return None;
    }
    let segments: Vec<&str> = parsed.path_segments()?.collect();
    if segments.len() >= 3
        && segments[0].eq_ignore_ascii_case("files")
        && segments[1].eq_ignore_ascii_case("file")
    {
        let prefix = segments[2].split('-').next()?;
        if !prefix.is_empty() && prefix.bytes().all(|b| b.is_ascii_digit()) {
            return Some(prefix.to_owned());
        }
    }
    None
}

pub(crate) fn url_hash_candidates(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    let mut candidates = Vec::new();
    if trimmed.is_empty() {
        return candidates;
    }
    candidates.push(sha256_hex(trimmed));
    let canon = canonical_url(trimmed);
    if canon != trimmed {
        candidates.push(sha256_hex(&canon));
    }
    if let Ok(mut parsed_canon) = reqwest::Url::parse(&canon)
        && let Some(host) = parsed_canon.host_str().map(str::to_ascii_lowercase)
        && matches!(
            host.as_str(),
            "deadlystream.com" | "nexusmods.com" | "moddb.com" | "gamefront.com"
        )
    {
        let with_www = format!("www.{host}");
        if parsed_canon.set_host(Some(&with_www)).is_ok() {
            let mut text = parsed_canon.to_string();
            if parsed_canon.query().is_none() && text.ends_with('/') {
                text.pop();
            }
            candidates.push(sha256_hex(&text));
        }
    }
    if let Ok(parsed) = reqwest::Url::parse(trimmed) {
        let host = parsed.host_str().unwrap_or("").to_ascii_lowercase();
        let path_empty = parsed.path().trim_matches('/').is_empty();
        if is_mega_host(&host)
            && path_empty
            && let Some(fragment) = parsed.fragment()
        {
            let frag_digest = &sha256_hex(fragment)[..16];
            let scheme = if parsed.scheme().eq_ignore_ascii_case("http") {
                "http"
            } else {
                "https"
            };
            let cache_link = format!("{scheme}://{host}{MEGA_FRAGMENT_SEGMENT}{frag_digest}");
            candidates.push(sha256_hex(&cache_link));
            candidates.push(sha256_hex(&format!(
                "https://{host}{MEGA_FRAGMENT_SEGMENT}{frag_digest}"
            )));
        }
        // Also match queryless form when query is only UI tabs like `?tab=description`.
        if let Some(q) = parsed.query()
            && q.eq_ignore_ascii_case("tab=description")
        {
            let mut stripped = parsed.clone();
            stripped.set_query(None);
            candidates.push(sha256_hex(&canonical_url(stripped.as_str())));
        }
    }
    candidates.sort();
    candidates.dedup();
    candidates
}

pub(crate) fn normalize_source_urls(raw_urls: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for raw in raw_urls {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        // Avoid persisting ephemeral one-time download keys from nxm:// links.
        let is_nxm = trimmed.len() >= 6 && trimmed[..6].eq_ignore_ascii_case("nxm://");
        let canon = canonical_url(trimmed);
        if !is_nxm && seen.insert(trimmed.to_owned()) {
            out.push(trimmed.to_owned());
        }
        if !canon.is_empty() && seen.insert(canon.clone()) {
            out.push(canon);
        }
    }
    out
}

fn build_index(catalog: Catalog) -> CatalogIndex {
    let mut by_sha256 = HashMap::new();
    let mut by_info_hash = HashMap::new();
    let mut by_canonical_url: HashMap<String, Vec<usize>> = HashMap::new();
    let mut by_url_hash: HashMap<String, Vec<usize>> = HashMap::new();
    let mut by_deadlystream_id: HashMap<String, Vec<usize>> = HashMap::new();
    let mut by_mega_bare_url: HashMap<String, Vec<usize>> = HashMap::new();

    for (idx, entry) in catalog.entries.iter().enumerate() {
        by_sha256
            .entry(entry.sha256.to_ascii_lowercase())
            .or_insert(idx);
        by_info_hash
            .entry(entry.info_hash.to_ascii_lowercase())
            .or_insert(idx);
        for url in &entry.urls {
            let canon = canonical_url(url);
            if !canon.is_empty() {
                by_canonical_url.entry(canon).or_default().push(idx);
                by_url_hash
                    .entry(sha256_hex(url.trim()))
                    .or_default()
                    .push(idx);
            }
            if let Some(ds_id) = deadlystream_file_id(url) {
                by_deadlystream_id.entry(ds_id).or_default().push(idx);
            }
            if let Some(bare_mega) = mega_bare_from_url(url) {
                by_mega_bare_url.entry(bare_mega).or_default().push(idx);
            }
        }
        for hash in &entry.url_hashes {
            by_url_hash
                .entry(hash.to_ascii_lowercase())
                .or_default()
                .push(idx);
        }
    }

    CatalogIndex {
        catalog,
        by_sha256,
        by_info_hash,
        by_canonical_url,
        by_url_hash,
        by_deadlystream_id,
        by_mega_bare_url,
    }
}

fn builtin_index() -> &'static CatalogIndex {
    BUILTIN_INDEX.get_or_init(|| {
        let decoder = flate2::read::GzDecoder::new(&include_bytes!("resource_index.gz")[..]);
        let parsed: Catalog =
            serde_json::from_reader(decoder).expect("valid embedded resource index");
        build_index(parsed)
    })
}

fn dynamic_state() -> &'static RwLock<DynamicState> {
    DYNAMIC_INDEX.get_or_init(|| {
        RwLock::new(DynamicState {
            index: build_index(Catalog {
                schema: 1,
                piece_length: crate::p2p::PIECE_LENGTH,
                entries: Vec::new(),
            }),
            loaded_dirs: HashSet::new(),
            epoch: 0,
            persisted_epochs: HashMap::new(),
        })
    })
}

fn dir_key(dir: &Path) -> PathBuf {
    if let Ok(canonical) = std::fs::canonicalize(dir) {
        return canonical;
    }
    let abs = std::path::absolute(dir).unwrap_or_else(|_| dir.to_path_buf());
    for ancestor in abs.ancestors().skip(1) {
        if let Ok(canon_ancestor) = std::fs::canonicalize(ancestor)
            && let Ok(rel) = abs.strip_prefix(ancestor)
        {
            return canon_ancestor.join(rel);
        }
    }
    abs
}

pub fn load_dynamic_dir(dir: &Path) -> Result<()> {
    let key = dir_key(dir);
    {
        let state = dynamic_state().read().unwrap();
        if state.loaded_dirs.contains(&key) {
            return Ok(());
        }
    }
    let file = dir.join(LOCAL_INDEX_FILENAME);
    let loaded = if file.is_file() {
        Some(load_catalog_file(&file)?)
    } else {
        None
    };
    let mut state = dynamic_state().write().unwrap();
    if !state.loaded_dirs.insert(key.clone()) {
        return Ok(());
    }
    if let Some(catalog) = loaded {
        let was_empty = state.index.catalog.entries.is_empty();
        let mut entries = state.index.catalog.entries.clone();
        let mut modified = false;
        for mut entry in catalog.entries {
            normalize_entry(&mut entry);
            if let Some(existing) = entries
                .iter_mut()
                .find(|e| e.sha256.eq_ignore_ascii_case(&entry.sha256))
            {
                if merge_entry_metadata(existing, &entry) {
                    modified = true;
                }
            } else {
                entries.push(entry);
                modified = true;
            }
        }
        if modified {
            if !was_empty {
                state.epoch = state.epoch.saturating_add(1);
            } else {
                let epoch = state.epoch;
                state.persisted_epochs.insert(key, epoch);
            }
            state.index = build_index(Catalog {
                schema: 1,
                piece_length: crate::p2p::PIECE_LENGTH,
                entries,
            });
        } else if was_empty {
            let epoch = state.epoch;
            state.persisted_epochs.insert(key, epoch);
        }
    }
    Ok(())
}

fn normalize_entry(entry: &mut CatalogEntry) {
    entry.sha256 = entry.sha256.trim().to_ascii_lowercase();
    entry.info_hash = entry.info_hash.trim().to_ascii_lowercase();
    entry.urls = normalize_source_urls(&entry.urls);
    let mut hashes = entry
        .url_hashes
        .iter()
        .map(|h| h.trim().to_ascii_lowercase())
        .filter(|h| !h.is_empty())
        .collect::<Vec<_>>();
    for u in &entry.urls {
        hashes.extend(url_hash_candidates(u));
    }
    hashes.sort();
    hashes.dedup();
    entry.url_hashes = hashes;
}

fn merge_entry_metadata(existing: &mut CatalogEntry, incoming: &CatalogEntry) -> bool {
    let mut changed = false;
    for url in &incoming.urls {
        if !existing.urls.iter().any(|u| u == url) {
            existing.urls.push(url.clone());
            changed = true;
        }
    }
    let mut merged_hashes = existing.url_hashes.clone();
    let prev_len = merged_hashes.len();
    merged_hashes.extend(incoming.url_hashes.iter().cloned());
    merged_hashes.sort();
    merged_hashes.dedup();
    if merged_hashes.len() != prev_len || merged_hashes != existing.url_hashes {
        existing.url_hashes = merged_hashes;
        changed = true;
    }
    if incoming.primary && !existing.primary {
        existing.primary = true;
        changed = true;
    }
    if existing.version.is_none() && incoming.version.is_some() {
        existing.version.clone_from(&incoming.version);
        changed = true;
    }
    if existing.file_id.is_none() && incoming.file_id.is_some() {
        existing.file_id.clone_from(&incoming.file_id);
        changed = true;
    }
    if existing.uploaded_at.is_none() && incoming.uploaded_at.is_some() {
        existing.uploaded_at.clone_from(&incoming.uploaded_at);
        changed = true;
    }
    changed
}

pub fn register_entry(entry: CatalogEntry, persist_dir: Option<&Path>) -> Result<CatalogEntry> {
    let mut entries = register_batch(vec![entry], persist_dir, false)?;
    Ok(entries.pop().expect("single registered entry"))
}

pub fn register_batch(
    mut incoming: Vec<CatalogEntry>,
    persist_dir: Option<&Path>,
    full_page_snapshot: bool,
) -> Result<Vec<CatalogEntry>> {
    ensure!(!incoming.is_empty(), "Cannot register empty entry batch");
    if let Some(dir) = persist_dir {
        load_dynamic_dir(dir)?;
    }
    for entry in &mut incoming {
        normalize_entry(entry);
    }
    let batch_shas: HashSet<String> = incoming.iter().map(|e| e.sha256.clone()).collect();
    let batch_canon_urls: HashSet<String> = incoming
        .iter()
        .filter(|e| e.primary)
        .flat_map(|e| e.urls.iter().map(|u| canonical_url(u)))
        .filter(|u| !u.is_empty())
        .collect();

    let mut state = dynamic_state().write().unwrap();
    let mut entries = state.index.catalog.entries.clone();
    let mut changed = false;

    if !batch_canon_urls.is_empty() {
        for old in &mut entries {
            if !old.primary || batch_shas.contains(&old.sha256) {
                continue;
            }
            let shared_canons: Vec<String> = old
                .urls
                .iter()
                .map(|u| canonical_url(u))
                .filter(|u| batch_canon_urls.contains(u))
                .collect();
            if shared_canons.is_empty() {
                continue;
            }
            let demote = full_page_snapshot
                || shared_canons.iter().any(|u| is_single_file_url(u))
                || incoming.iter().any(|new| {
                    new.primary
                        && new.name.eq_ignore_ascii_case(&old.name)
                        && new
                            .urls
                            .iter()
                            .any(|u| shared_canons.contains(&canonical_url(u)))
                });
            if demote {
                old.primary = false;
                changed = true;
            }
        }
    }

    let mut result_shas = Vec::with_capacity(incoming.len());
    for entry in incoming {
        result_shas.push(entry.sha256.clone());
        if let Some(existing) = entries
            .iter_mut()
            .find(|e| e.sha256.eq_ignore_ascii_case(&entry.sha256))
        {
            if merge_entry_metadata(existing, &entry) {
                changed = true;
            }
        } else {
            entries.push(entry);
            changed = true;
        }
    }

    if changed {
        state.epoch = state.epoch.saturating_add(1);
        state.index = build_index(Catalog {
            schema: 1,
            piece_length: crate::p2p::PIECE_LENGTH,
            entries,
        });
    }

    if let Some(dir) = persist_dir {
        let key = dir_key(dir);
        let path = dir.join(LOCAL_INDEX_FILENAME);
        let in_sync = path.is_file() && state.persisted_epochs.get(&key) == Some(&state.epoch);
        if changed || !in_sync {
            std::fs::create_dir_all(dir)?;
            let bytes = serde_json::to_vec_pretty(&state.index.catalog)?;
            crate::recovery::atomic_write(&path, &bytes)?;
            let epoch = state.epoch;
            state.persisted_epochs.insert(key, epoch);
        }
    }

    let registered = result_shas
        .iter()
        .map(|sha| {
            let idx = state.index.by_sha256[sha];
            state.index.catalog.entries[idx].clone()
        })
        .collect();
    Ok(registered)
}

pub fn entries() -> &'static [CatalogEntry] {
    &builtin_index().catalog.entries
}

pub fn lookup_by_sha256(sha256: &str) -> Option<CatalogEntry> {
    let key = sha256.trim().to_ascii_lowercase();
    if let Some(state) = DYNAMIC_INDEX.get() {
        let guard = state.read().unwrap();
        if let Some(&i) = guard.index.by_sha256.get(&key) {
            return Some(guard.index.catalog.entries[i].clone());
        }
    }
    let idx = builtin_index();
    idx.by_sha256
        .get(&key)
        .map(|&i| idx.catalog.entries[i].clone())
}

pub fn lookup_by_info_hash(info_hash: &str) -> Option<CatalogEntry> {
    let key = info_hash.trim().to_ascii_lowercase();
    if let Some(state) = DYNAMIC_INDEX.get() {
        let guard = state.read().unwrap();
        if let Some(&i) = guard.index.by_info_hash.get(&key) {
            return Some(guard.index.catalog.entries[i].clone());
        }
    }
    let idx = builtin_index();
    idx.by_info_hash
        .get(&key)
        .map(|&i| idx.catalog.entries[i].clone())
}

fn collect_matches(idx: &CatalogIndex, url: &str) -> Vec<CatalogEntry> {
    let mut indices = Vec::new();
    let canon = canonical_url(url);
    if let Some(list) = idx.by_canonical_url.get(&canon) {
        indices.extend(list.iter().copied());
    }
    for hash in url_hash_candidates(url) {
        if let Some(list) = idx.by_url_hash.get(&hash) {
            indices.extend(list.iter().copied());
        }
    }
    if indices.is_empty()
        && let Ok(parsed) = reqwest::Url::parse(url.trim())
        && let Some(host) = parsed.host_str().map(str::to_ascii_lowercase)
        && is_mega_host(&host)
        && parsed.fragment().is_none_or(|f| f.is_empty())
        && let Some(list) = idx.by_mega_bare_url.get(&canon)
    {
        indices.extend(list.iter().copied());
    }
    if indices.is_empty()
        && let Some(ds_id) = deadlystream_file_id(url)
        && let Some(list) = idx.by_deadlystream_id.get(&ds_id)
    {
        indices.extend(list.iter().copied());
    }
    let mut seen_idx = HashSet::new();
    let mut out = Vec::new();
    for i in indices {
        if seen_idx.insert(i) {
            out.push(idx.catalog.entries[i].clone());
        }
    }
    out
}

fn dedup_by_name(entries: Vec<CatalogEntry>) -> Vec<CatalogEntry> {
    let mut seen_names = HashSet::new();
    entries
        .into_iter()
        .filter(|e| seen_names.insert(e.name.to_ascii_lowercase()))
        .collect()
}

/// Primary archive entries matching `url` for automatic bare-page planning.
pub fn lookup_url(url: &str) -> Vec<CatalogEntry> {
    let dyn_all = DYNAMIC_INDEX
        .get()
        .map(|state| collect_matches(&state.read().unwrap().index, url))
        .unwrap_or_default();
    let dyn_primary: Vec<CatalogEntry> = dyn_all.iter().filter(|e| e.primary).cloned().collect();
    if !dyn_primary.is_empty() {
        return dedup_by_name(dyn_primary);
    }

    let builtin_all = collect_matches(builtin_index(), url);
    let builtin_primary: Vec<CatalogEntry> =
        builtin_all.iter().filter(|e| e.primary).cloned().collect();
    if !builtin_primary.is_empty() {
        return dedup_by_name(builtin_primary);
    }

    let mut fallback = dyn_all;
    fallback.extend(builtin_all);
    dedup_by_name(fallback)
}

/// Best matching catalog entry for `url` and an optional filename or authored SHA-256.
pub fn lookup_target(
    url: &str,
    filename: Option<&str>,
    expected_sha256: Option<&str>,
) -> Option<CatalogEntry> {
    if let Some(sha) = expected_sha256
        && let Some(entry) = lookup_by_sha256(sha)
    {
        return Some(entry);
    }
    let dyn_matches = DYNAMIC_INDEX
        .get()
        .map(|state| collect_matches(&state.read().unwrap().index, url))
        .unwrap_or_default();
    let builtin_matches = collect_matches(builtin_index(), url);

    if let Some(name) = filename {
        for group in [
            dyn_matches.iter().filter(|e| e.primary).collect::<Vec<_>>(),
            builtin_matches
                .iter()
                .filter(|e| e.primary)
                .collect::<Vec<_>>(),
            dyn_matches.iter().collect::<Vec<_>>(),
            builtin_matches.iter().collect::<Vec<_>>(),
        ] {
            if let Some(entry) = group
                .into_iter()
                .find(|e| e.name.eq_ignore_ascii_case(name))
            {
                return Some(entry.clone());
            }
        }
        return None;
    }

    let dyn_primary: Vec<CatalogEntry> =
        dyn_matches.iter().filter(|e| e.primary).cloned().collect();
    if dyn_primary.len() == 1 {
        return Some(dyn_primary.into_iter().next().unwrap());
    }
    if !dyn_primary.is_empty() {
        return None;
    }

    let builtin_primary: Vec<CatalogEntry> = builtin_matches
        .iter()
        .filter(|e| e.primary)
        .cloned()
        .collect();
    if builtin_primary.len() == 1 {
        return Some(builtin_primary.into_iter().next().unwrap());
    }

    let mut combined = dyn_matches;
    combined.extend(builtin_matches);
    if combined.len() == 1 {
        return Some(combined.into_iter().next().unwrap());
    }
    None
}

pub fn load_catalog_file(path: &Path) -> Result<Catalog> {
    let bytes = std::fs::read(path)
        .with_context(|| format!("Could not read peer catalog {}", path.display()))?;
    let catalog: Catalog = serde_json::from_slice(&bytes)
        .with_context(|| format!("Invalid peer catalog JSON in {}", path.display()))?;
    ensure!(
        catalog.schema == 1,
        "Unsupported peer catalog schema {}",
        catalog.schema
    );
    Ok(catalog)
}
