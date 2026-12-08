//! Embedded and external resource catalog mapping guide archive URLs and names
//! to verified BitTorrent v1 identities and `TorrentInfo` metadata.
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    path::Path,
    sync::OnceLock,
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
}

static BUILTIN_INDEX: OnceLock<CatalogIndex> = OnceLock::new();

pub fn canonical_url(raw: &str) -> String {
    let trimmed = raw.trim();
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
            .filter(|_| host == "www.deadlystream.com")
            .unwrap_or(host);
        let _ = parsed.set_host(Some(stripped));
        if (host == "mega.nz" || host == "mega.co.nz")
            && parsed.path().trim_matches('/').is_empty()
            && let Some(fragment) = raw_fragment.as_deref().filter(|f| !f.is_empty())
        {
            let frag_digest = &sha256_hex(fragment)[..16];
            parsed.set_path(&format!("/modsync-fragment/{frag_digest}"));
            parsed.set_query(None);
        } else if (host == "nexusmods.com" || host.ends_with(".nexusmods.com"))
            && parsed.query().is_some()
        {
            let kept: Vec<(String, String)> = parsed
                .query_pairs()
                .filter(|(k, _)| !k.eq_ignore_ascii_case("tab"))
                .map(|(k, v)| (k.into_owned(), v.into_owned()))
                .collect();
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
    let mut text = parsed.to_string();
    if parsed.query().is_none() && text.ends_with('/') {
        text.pop();
    }
    text
}

fn sha256_hex(input: &str) -> String {
    format!("{:x}", Sha256::digest(input.as_bytes()))
}

fn deadlystream_file_id(url: &str) -> Option<String> {
    let parsed = reqwest::Url::parse(url.trim()).ok()?;
    let host = parsed.host_str()?.to_ascii_lowercase();
    if host != "deadlystream.com" && !host.ends_with(".deadlystream.com") {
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

fn url_hash_candidates(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    let mut candidates = Vec::new();
    candidates.push(sha256_hex(trimmed));
    let canon = canonical_url(trimmed);
    if canon != trimmed {
        candidates.push(sha256_hex(&canon));
    }
    if let Ok(parsed) = reqwest::Url::parse(trimmed) {
        let host = parsed.host_str().unwrap_or("").to_ascii_lowercase();
        let path_empty = parsed.path().trim_matches('/').is_empty();
        if (host == "mega.nz" || host == "mega.co.nz")
            && path_empty
            && let Some(fragment) = parsed.fragment()
        {
            let frag_digest = &sha256_hex(fragment)[..16];
            let scheme = if parsed.scheme().eq_ignore_ascii_case("http") {
                "http"
            } else {
                "https"
            };
            let cache_link = format!("{scheme}://{host}/modsync-fragment/{frag_digest}");
            candidates.push(sha256_hex(&cache_link));
            candidates.push(sha256_hex(&format!(
                "https://{host}/modsync-fragment/{frag_digest}"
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

fn build_index(catalog: Catalog) -> CatalogIndex {
    let mut by_sha256 = HashMap::new();
    let mut by_info_hash = HashMap::new();
    let mut by_canonical_url: HashMap<String, Vec<usize>> = HashMap::new();
    let mut by_url_hash: HashMap<String, Vec<usize>> = HashMap::new();
    let mut by_deadlystream_id: HashMap<String, Vec<usize>> = HashMap::new();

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
    }
}

fn index() -> &'static CatalogIndex {
    BUILTIN_INDEX.get_or_init(|| {
        let parsed: Catalog = serde_json::from_str(include_str!("p2p_catalog.json"))
            .expect("valid embedded p2p catalog");
        build_index(parsed)
    })
}

pub fn entries() -> &'static [CatalogEntry] {
    &index().catalog.entries
}

pub fn lookup_by_sha256(sha256: &str) -> Option<&'static CatalogEntry> {
    let idx = index();
    idx.by_sha256
        .get(&sha256.trim().to_ascii_lowercase())
        .map(|&i| &idx.catalog.entries[i])
}

pub fn lookup_by_info_hash(info_hash: &str) -> Option<&'static CatalogEntry> {
    let idx = index();
    idx.by_info_hash
        .get(&info_hash.trim().to_ascii_lowercase())
        .map(|&i| &idx.catalog.entries[i])
}

fn collect_matches<'a>(idx: &'a CatalogIndex, url: &str) -> Vec<&'a CatalogEntry> {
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
        && let Some(ds_id) = deadlystream_file_id(url)
        && let Some(list) = idx.by_deadlystream_id.get(&ds_id)
    {
        indices.extend(list.iter().copied());
    }
    let mut seen_idx = HashSet::new();
    let mut out = Vec::new();
    for i in indices {
        if seen_idx.insert(i) {
            out.push(&idx.catalog.entries[i]);
        }
    }
    out
}

/// Primary archive entries matching `url` for automatic bare-page planning.
pub fn lookup_url(url: &str) -> Vec<&'static CatalogEntry> {
    let idx = index();
    let all = collect_matches(idx, url);
    let mut primary: Vec<&CatalogEntry> = all.iter().copied().filter(|e| e.primary).collect();
    if primary.is_empty() {
        primary = all;
    }
    let mut seen_names = HashSet::new();
    primary
        .into_iter()
        .filter(|e| seen_names.insert(e.name.to_ascii_lowercase()))
        .collect()
}

/// Best matching catalog entry for `url` and an optional filename or authored SHA-256.
pub fn lookup_target(
    url: &str,
    filename: Option<&str>,
    expected_sha256: Option<&str>,
) -> Option<&'static CatalogEntry> {
    if let Some(sha) = expected_sha256
        && let Some(entry) = lookup_by_sha256(sha)
    {
        return Some(entry);
    }
    let idx = index();
    let matches = collect_matches(idx, url);
    if let Some(name) = filename {
        if let Some(entry) = matches
            .iter()
            .copied()
            .find(|e| e.primary && e.name.eq_ignore_ascii_case(name))
        {
            return Some(entry);
        }
        if let Some(entry) = matches
            .iter()
            .copied()
            .find(|e| e.name.eq_ignore_ascii_case(name))
        {
            return Some(entry);
        }
        return None;
    }
    let primary: Vec<&CatalogEntry> = matches.iter().copied().filter(|e| e.primary).collect();
    if primary.len() == 1 {
        return Some(primary[0]);
    }
    if matches.len() == 1 {
        return Some(matches[0]);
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
