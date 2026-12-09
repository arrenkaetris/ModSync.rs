use anyhow::{Context, Result, ensure};
use librqbit::{AddTorrent, Session};
use sha2::{Digest, Sha256};
#[cfg(not(unix))]
use std::io::{Seek, SeekFrom};
use std::{
    collections::{BTreeMap, HashSet, VecDeque},
    fs::{File, OpenOptions},
    io::{Read, Write},
    net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream, UdpSocket},
    num::NonZeroU32,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SeedInfo {
    pub magnet: String,
    pub sha256: String,
    pub peer: Option<String>,
    /// Base64 of the bencoded info dictionary, for the guide's `TorrentInfo`.
    /// Printed only by the proxied mint; the legacy line is unchanged.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub torrent_info: Option<String>,
}

#[derive(serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TorrentInspection {
    pub sha256: String,
    pub expected_sha256: Option<String>,
    pub info_hash: String,
    pub name: Option<String>,
    pub torrent_info_valid: bool,
    pub torrent_length: Option<u64>,
    pub matches_content_hash: bool,
}

/// Verify a local archive against an already-authored torrent identity.
///
/// This is deliberately offline: a SHA-256 cannot be used to search the
/// BitTorrent network, and accepting a peer-discovered mapping would let an
/// untrusted swarm authorize its own bytes. Guides authorize the mapping with
/// Magnet, ContentHashSHA256, and optionally TorrentInfo.
pub fn inspect(
    archive: &Path,
    magnet: &str,
    expected_sha256: Option<&str>,
    torrent_info: Option<&str>,
    options: &crate::archive::Options,
) -> Result<TorrentInspection> {
    ensure!(archive.is_file(), "Inspect archive does not exist");
    crate::archive::verify(archive, archive, options, &AtomicBool::new(false))?;
    let sha256 = file_sha256(archive)?;
    let magnet = sanitize_magnet(magnet, &[])?;
    let expected = expected_sha256.map(str::to_ascii_lowercase);
    if let Some(expected) = &expected {
        ensure!(
            expected.len() == 64 && expected.bytes().all(|b| b.is_ascii_hexdigit()),
            "Expected SHA-256 must be 64 hexadecimal characters"
        );
    }
    let checked = match torrent_info {
        Some(b64) => Some(check_torrent_info(&base64_decode(b64)?, &magnet.info_hash)?),
        None => {
            let expected_opaque = opaque_torrent_name(&sha256)?;
            if magnet
                .name
                .as_deref()
                .is_some_and(|n| n.eq_ignore_ascii_case(&expected_opaque))
            {
                let rebuilt =
                    rebuild_encrypted_single_info(archive, &sha256, &AtomicBool::new(false))?;
                Some(check_torrent_info(&rebuilt, &magnet.info_hash)?)
            } else if magnet.name.is_none() {
                let rebuilt =
                    rebuild_encrypted_single_info(archive, &sha256, &AtomicBool::new(false))?;
                check_torrent_info(&rebuilt, &magnet.info_hash).ok()
            } else {
                None
            }
        }
    };
    let matches_content_hash = expected
        .as_deref()
        .is_none_or(|expected| expected.eq_ignore_ascii_case(&sha256));
    if let Some(checked) = &checked {
        ensure!(
            checked.length == std::fs::metadata(archive)?.len(),
            "TorrentInfo length does not match the archive"
        );
    }
    Ok(TorrentInspection {
        sha256,
        expected_sha256: expected,
        info_hash: magnet.info_hash,
        name: checked
            .as_ref()
            .map(|checked| checked.name.clone())
            .or(magnet.name),
        torrent_info_valid: checked.is_some(),
        torrent_length: checked.map(|checked| checked.length),
        matches_content_hash,
    })
}

pub const PIECE_LENGTH: u32 = 2 * 1024 * 1024;

/// Validate an authored archive, derive its canonical encrypted torrent identity,
/// announce it to the swarm, and seed until Ctrl+C.
pub fn seed(archive: &Path, trackers: Vec<String>) -> Result<SeedInfo> {
    ensure!(archive.is_file(), "Seed archive does not exist");
    let cancelled = stop_signal_flag()?;
    let entry = derive_encrypted_torrent_cancelled(
        archive,
        &[],
        &crate::archive::Options::default(),
        &cancelled,
    )?;
    let info_bytes = base64_decode(&entry.torrent_info)?;
    let share_root = default_share_root();
    let mut started_peer = None;
    let outcome = share_authored(
        archive,
        AuthoredTorrent {
            magnet: &entry.magnet,
            torrent_info: Some(&info_bytes),
        },
        &entry.sha256,
        ShareTransport::Direct {
            upload_bps: None,
            share_root: &share_root,
            trackers: &trackers,
            allow_i2p: false,
        },
        ShareUntil {
            max_duration: None,
            max_ratio: None,
        },
        &cancelled,
        |peer| {
            started_peer = peer.map(|p| p.to_string());
            if let Ok(line) = serde_json::to_string(&SeedInfo {
                magnet: entry.magnet.clone(),
                sha256: entry.sha256.clone(),
                peer: started_peer.clone(),
                torrent_info: Some(entry.torrent_info.clone()),
            }) {
                println!("{line}");
                let _ = std::io::stdout().flush();
            }
        },
    )?;
    match outcome {
        ShareOutcome::Stopped { .. } => Ok(SeedInfo {
            magnet: entry.magnet,
            sha256: entry.sha256,
            peer: started_peer,
            torrent_info: Some(entry.torrent_info),
        }),
        other => anyhow::bail!("Not shared: {}", serde_json::to_string(&other)?),
    }
}

fn seed_plain(archive: &Path, trackers: Vec<String>) -> Result<SeedInfo> {
    ensure!(archive.is_file(), "Seed archive does not exist");
    crate::archive::verify(
        archive,
        archive,
        &crate::archive::Options::default(),
        &AtomicBool::new(false),
    )?;
    let sha256 = file_sha256(archive)?;
    let cancelled = stop_signal_flag()?;
    // librqbit opens served files for writing, so it gets a verified copy
    // under the same name, never the user's file.
    let name = archive
        .file_name()
        .and_then(|n| n.to_str())
        .context("Seed archive needs a UTF-8 file name")?;
    let copy = ShareCopy::create(archive, name, &default_share_root(), &sha256)?
        .context("Seed archive changed while it was copied")?;
    ensure!(!cancelled.load(Ordering::Relaxed), "Seeding cancelled");
    let runtime = tokio::runtime::Runtime::new()?;
    let magnet = runtime.block_on(async {
        let session = session(copy.dir.path().to_path_buf()).await?;
        let (torrent, _) = session
            .create_and_serve_torrent(
                &copy.path,
                librqbit::CreateTorrentOptions {
                    trackers,
                    piece_length: Some(PIECE_LENGTH),
                    ..Default::default()
                },
            )
            .await?;
        let magnet = torrent.as_magnet().to_string();
        let peer = session
            .listen_addr()
            .map(|address| local_peer(address.port()).to_string());
        println!(
            "{}",
            serde_json::to_string(&SeedInfo {
                magnet: magnet.clone(),
                sha256: sha256.clone(),
                peer: peer.clone(),
                torrent_info: None,
            })?
        );
        let _ = std::io::stdout().flush();
        wait_for_cancel(&cancelled).await;
        session.stop().await;
        Ok::<_, anyhow::Error>((magnet, peer))
    })?;
    Ok(SeedInfo {
        magnet: magnet.0,
        sha256,
        peer: magnet.1,
        torrent_info: None,
    })
}

/// Download one archive from the BitTorrent swarm and publish it only after
/// both the authored SHA-256 and archive integrity checks pass.
pub fn fetch(
    magnet: &str,
    destination: &Path,
    sha256: &str,
    peers: Vec<SocketAddr>,
    cancelled: &AtomicBool,
    options: &crate::archive::Options,
) -> Result<()> {
    fetch_direct(magnet, None, destination, sha256, peers, cancelled, options)
}

/// The direct (`--no-proxy`) download. With `torrent` it adds the torrent from
/// its authored metadata instead of the magnet.
fn fetch_direct(
    magnet: &str,
    torrent: Option<&CheckedInfo>,
    destination: &Path,
    sha256: &str,
    peers: Vec<SocketAddr>,
    cancelled: &AtomicBool,
    options: &crate::archive::Options,
) -> Result<()> {
    ensure!(magnet.starts_with("magnet:?"), "A magnet URI is required");
    ensure!(!destination.exists(), "Download destination already exists");
    ensure!(
        sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit()),
        "A 64-digit SHA-256 is required"
    );
    let parent = destination
        .parent()
        .context("Choose a destination folder")?;
    let download = tempfile::Builder::new()
        .prefix(".modsync-torrent-")
        .tempdir_in(parent)?;
    let sanitized = sanitize_magnet(magnet, &[])?;
    let runtime = tokio::runtime::Runtime::new()?;
    runtime.block_on(async {
        let session = session(download.path().to_path_buf()).await?;
        let result = async {
            ensure!(!cancelled.load(Ordering::Acquire), "Download cancelled");
            let options = || librqbit::AddTorrentOptions {
                initial_peers: (!peers.is_empty()).then(|| peers.clone()),
                trackers: Some(sanitized.all_trackers.clone()),
                ..Default::default()
            };
            let pending = async {
                let add = match torrent {
                    Some(torrent) => AddTorrent::from_bytes(torrent.torrent.clone()),
                    None => AddTorrent::from_bytes(
                        resolve_checked_info(
                            &session,
                            AddTorrent::from_url(magnet),
                            options(),
                            &sanitized.info_hash,
                            download.path(),
                        )
                        .await?
                        .torrent,
                    ),
                };
                session.add_torrent(add, Some(options())).await
            };
            let handle = tokio::select! {
                added = pending => added?.into_handle().context("Torrent did not start")?,
                _ = wait_for_cancel(cancelled) => anyhow::bail!("Download cancelled"),
                _ = tokio::time::sleep(Duration::from_secs(120)) => {
                    return Err(PeerUnavailable::Stalled.into());
                }
            };
            tokio::select! {
                result = handle.wait_until_completed() => result,
                _ = wait_for_cancel(cancelled) => Err(anyhow::anyhow!("Download cancelled")),
            }
        }
        .await;
        session.stop().await;
        result?;
        Ok::<_, anyhow::Error>(())
    })?;
    let downloaded_file = only_file(download.path())?;
    let torrent_name = torrent
        .map(|t| t.name.as_str())
        .or_else(|| downloaded_file.file_name().and_then(|n| n.to_str()));
    let cipher = resolve_stream_cipher(&sanitized.info_hash, sha256, torrent_name)?;
    publish_with_cipher(
        &downloaded_file,
        destination,
        sha256,
        cipher,
        cancelled,
        options,
    )
}

async fn resolve_checked_info(
    session: &std::sync::Arc<Session>,
    add: AddTorrent<'_>,
    options: librqbit::AddTorrentOptions,
    info_hash: &str,
    download: &Path,
) -> Result<CheckedInfo> {
    let listed = session
        .add_torrent(
            add,
            Some(librqbit::AddTorrentOptions {
                list_only: true,
                ..options
            }),
        )
        .await?;
    let librqbit::AddTorrentResponse::ListOnly(listed) = listed else {
        anyhow::bail!("Torrent metadata did not resolve");
    };
    let parsed = librqbit::torrent_from_bytes(&listed.torrent_bytes)
        .map_err(|error| anyhow::anyhow!("Torrent metadata is invalid: {error}"))?;
    let checked = check_torrent_info(parsed.info.raw_bytes.as_ref(), info_hash)?;
    ensure!(
        fs2::available_space(download)? >= checked.length,
        "Not enough free space for the torrent"
    );
    Ok(checked)
}

async fn session(root: PathBuf) -> Result<std::sync::Arc<Session>> {
    direct_session(root, None, None).await
}

/// Peer timeouts for ModSync's own sharing sessions. librqbit drops a peer
/// that sends nothing for 10 s (`peer_connection.rs`, `read_message` with the
/// default `read_write_timeout`), while its keep-alive is 120 s. A capped
/// seeder serving a full request queue hears nothing for longer than 10 s,
/// dropped the leecher, and an outbound-only seeder then redials only after
/// minutes. Wait longer than a standard keep-alive, and send ours sooner.
fn use_i2p_transport(extra_peers: &[SocketAddr]) -> bool {
    if !extra_peers.is_empty() {
        return false;
    }
    match std::env::var("MODSYNC_P2P_TRANSPORT") {
        Ok(value) => {
            let trimmed = value.trim();
            trimmed.is_empty()
                || trimmed.eq_ignore_ascii_case("auto")
                || trimmed.eq_ignore_ascii_case("cascade")
                || trimmed
                    .split(',')
                    .any(|part| part.trim().eq_ignore_ascii_case("i2p"))
        }
        Err(_) => true,
    }
}

pub fn use_cascade_transport(extra_peers: &[SocketAddr]) -> bool {
    extra_peers.is_empty()
        && !std::env::var("MODSYNC_P2P_TRANSPORT")
            .is_ok_and(|value| value.trim().eq_ignore_ascii_case("direct"))
}

fn i2p_download_peer_options() -> librqbit::PeerConnectionOptions {
    librqbit::PeerConnectionOptions {
        connect_timeout: Some(Duration::from_secs(45)),
        read_write_timeout: Some(Duration::from_secs(75)),
        keep_alive_interval: Some(Duration::from_secs(20)),
    }
}

fn sharing_peer_options() -> librqbit::PeerConnectionOptions {
    librqbit::PeerConnectionOptions {
        connect_timeout: Some(Duration::from_secs(60)),
        read_write_timeout: Some(Duration::from_secs(240)),
        keep_alive_interval: Some(Duration::from_secs(30)),
    }
}

/// Anonymous loopback session bridged strictly into I2P (`dht: None`, `lsd: disabled`,
/// loopback TCP listener + firewalling I2P SOCKS5 proxy + I2P HTTP OpenTracker bridge).
async fn i2p_session_configured(
    root: PathBuf,
    upload_bps: Option<NonZeroU32>,
    peer_opts: Option<librqbit::PeerConnectionOptions>,
    disable_upload: bool,
    concurrent_init_limit: Option<usize>,
    bridge: &crate::overlay_transport::I2pLoopbackBridge,
) -> Result<std::sync::Arc<Session>> {
    let trackers: HashSet<reqwest::Url> = bridge
        .local_trackers()
        .iter()
        .filter_map(|t| reqwest::Url::parse(t).ok())
        .collect();
    let session = Session::new_with_opts(
        root,
        librqbit::SessionOptions {
            disable_upload,
            dht: None,
            disable_local_service_discovery: true,
            connect: Some(librqbit::ConnectionOptions {
                proxy_url: Some(bridge.socks_url()),
                enable_tcp: true,
                peer_opts,
            }),
            listen: Some(librqbit::ListenerOptions {
                mode: librqbit::ListenerMode::TcpOnly,
                listen_addr: SocketAddr::from(([127, 0, 0, 1], 0)),
                enable_upnp_port_forwarding: false,
                announce_port: Some(6881),
                ipv4_only: true,
                ..Default::default()
            }),
            concurrent_init_limit,
            ipv4_only: true,
            persistence: None,
            fastresume: false,
            trackers,
            ratelimits: librqbit::limits::LimitsConfig {
                upload_bps,
                download_bps: None,
            },
            ..Default::default()
        },
    )
    .await?;
    let listen_port = session
        .listen_addr()
        .context("I2P session missing local BitTorrent listener")?
        .port();
    bridge.forward_to(listen_port).await?;
    Ok(session)
}

/// Today's direct session (listener, UPnP, DHT, LSD), with an upload cap.
async fn direct_session(
    root: PathBuf,
    upload_bps: Option<NonZeroU32>,
    peer_opts: Option<librqbit::PeerConnectionOptions>,
) -> Result<std::sync::Arc<Session>> {
    direct_session_configured(root, 0, upload_bps, peer_opts, false, &[], None).await
}

async fn direct_session_configured(
    root: PathBuf,
    listen_port: u16,
    upload_bps: Option<NonZeroU32>,
    peer_opts: Option<librqbit::PeerConnectionOptions>,
    disable_upload: bool,
    trackers: &[String],
    concurrent_init_limit: Option<usize>,
) -> Result<std::sync::Arc<Session>> {
    Session::new_with_opts(
        root,
        librqbit::SessionOptions {
            disable_upload,
            dht: Some(librqbit::DhtSessionConfig {
                bootstrap_addrs: None,
                port: (listen_port > 0).then_some(listen_port),
                persistence: None,
            }),
            connect: peer_opts.map(|peer_opts| librqbit::ConnectionOptions {
                peer_opts: Some(peer_opts),
                enable_tcp: true,
                ..Default::default()
            }),
            listen: Some(librqbit::ListenerOptions {
                mode: librqbit::ListenerMode::TcpAndUtp,
                listen_addr: SocketAddr::from(([0, 0, 0, 0], listen_port)),
                enable_upnp_port_forwarding: true,
                announce_port: (listen_port > 0).then_some(listen_port),
                ipv4_only: true,
                ..Default::default()
            }),
            concurrent_init_limit,
            ipv4_only: true,
            persistence: None,
            fastresume: false,
            trackers: trackers
                .iter()
                .filter_map(|t| reqwest::Url::parse(t).ok())
                .collect(),
            ratelimits: librqbit::limits::LimitsConfig {
                upload_bps,
                download_bps: None,
            },
            ..Default::default()
        },
    )
    .await
}

fn local_peer(port: u16) -> SocketAddr {
    UdpSocket::bind("0.0.0.0:0")
        .and_then(|socket| {
            socket.connect("192.0.2.1:9")?;
            socket.local_addr()
        })
        .map(|address| SocketAddr::new(address.ip(), port))
        .unwrap_or_else(|_| SocketAddr::from(([127, 0, 0, 1], port)))
}

async fn wait_for_cancel(cancelled: &AtomicBool) {
    while !cancelled.load(Ordering::Relaxed) {
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
}

fn only_file(root: &Path) -> Result<PathBuf> {
    let files: Vec<_> = walkdir::WalkDir::new(root)
        .into_iter()
        .filter_map(|entry| match entry {
            Ok(entry) if entry.file_type().is_file() => Some(Ok(entry.into_path())),
            Ok(_) => None,
            Err(error) => Some(Err(error.into())),
        })
        .collect::<Result<_>>()?;
    ensure!(
        files.len() == 1,
        "ModSync torrents must contain exactly one archive"
    );
    Ok(files.into_iter().next().unwrap())
}

fn publish_with_cipher(
    source: &Path,
    destination: &Path,
    expected_sha256: &str,
    cipher: Option<([u8; 32], [u8; 16])>,
    cancelled: &AtomicBool,
    options: &crate::archive::Options,
) -> Result<()> {
    use aes::cipher::{KeyIvInit, StreamCipher, generic_array::GenericArray};
    let mut source = File::open(source)?;
    let mut temp = tempfile::NamedTempFile::new_in(destination.parent().unwrap())?;
    let mut ctr = cipher.as_ref().map(|(key, iv)| {
        ctr::Ctr128BE::<aes::Aes256>::new(
            GenericArray::from_slice(key),
            GenericArray::from_slice(iv),
        )
    });
    let mut hash = Sha256::new();
    let mut buffer = [0u8; 64 * 1024];
    loop {
        ensure!(!cancelled.load(Ordering::Relaxed), "Download cancelled");
        let count = source.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        if let Some(stream) = ctr.as_mut() {
            stream.apply_keystream(&mut buffer[..count]);
        }
        hash.update(&buffer[..count]);
        temp.write_all(&buffer[..count])?;
    }
    ensure!(
        format!("{:x}", hash.finalize()).eq_ignore_ascii_case(expected_sha256),
        "SHA-256 mismatch; torrent discarded"
    );
    if crate::archive::is_archive_filename(destination) {
        crate::archive::verify(temp.path(), destination, options, cancelled)?;
    }
    temp.as_file().sync_all()?;
    temp.persist_noclobber(destination)
        .map_err(|error| error.error)?;
    Ok(())
}

pub(crate) fn decode_hex_32(hex_str: &str) -> Result<[u8; 32]> {
    let trimmed = hex_str.trim();
    ensure!(
        trimmed.len() == 64 && trimmed.bytes().all(|b| b.is_ascii_hexdigit()),
        "SHA-256 must be 64 hex characters"
    );
    let mut out = [0u8; 32];
    for (i, byte) in out.iter_mut().enumerate() {
        *byte =
            u8::from_str_radix(&trimmed[i * 2..i * 2 + 2], 16).context("Invalid hex in SHA-256")?;
    }
    Ok(out)
}

pub(crate) fn derive_p2p_cipher(plaintext_sha256: &str) -> Result<([u8; 32], [u8; 16])> {
    let raw = decode_hex_32(plaintext_sha256)?;
    let mut key_hasher = Sha256::new();
    key_hasher.update(b"modsync-p2p-aes256ctr-key-v1:");
    key_hasher.update(raw);
    let key: [u8; 32] = key_hasher.finalize().into();

    let mut iv_hasher = Sha256::new();
    iv_hasher.update(b"modsync-p2p-aes256ctr-iv-v1:");
    iv_hasher.update(raw);
    let iv_full = iv_hasher.finalize();
    let mut iv = [0u8; 16];
    iv.copy_from_slice(&iv_full[..16]);
    Ok((key, iv))
}

pub(crate) fn opaque_torrent_name(plaintext_sha256: &str) -> Result<String> {
    let raw = decode_hex_32(plaintext_sha256)?;
    let mut hasher = Sha256::new();
    hasher.update(b"modsync-p2p-opaque-name-v1:");
    hasher.update(raw);
    let digest = format!("{:x}", hasher.finalize());
    Ok(format!("{}.bin", &digest[..32]))
}

pub(crate) fn resolve_stream_cipher(
    info_hash: &str,
    plaintext_sha256: &str,
    torrent_name: Option<&str>,
) -> Result<Option<([u8; 32], [u8; 16])>> {
    if let Some(entry) = crate::resource_index::lookup_by_info_hash(info_hash) {
        return if entry.encrypted {
            Ok(Some(derive_p2p_cipher(&entry.sha256)?))
        } else {
            Ok(None)
        };
    }
    let expected_opaque = opaque_torrent_name(plaintext_sha256)?;
    if torrent_name.is_some_and(|n| n.eq_ignore_ascii_case(&expected_opaque)) {
        return Ok(Some(derive_p2p_cipher(plaintext_sha256)?));
    }
    Ok(None)
}

pub(crate) fn rebuild_encrypted_single_info(
    path: &Path,
    plaintext_sha256: &str,
    cancelled: &AtomicBool,
) -> Result<Vec<u8>> {
    let cipher = derive_p2p_cipher(plaintext_sha256)?;
    let opaque_name = opaque_torrent_name(plaintext_sha256)?;
    rebuild_single_info_with_cipher(path, &opaque_name, Some(cipher), cancelled)
}

pub fn derive_encrypted_torrent(
    archive: &Path,
    source_urls: &[String],
) -> Result<crate::resource_index::CatalogEntry> {
    derive_encrypted_torrent_cancelled(
        archive,
        source_urls,
        &crate::archive::Options::default(),
        &AtomicBool::new(false),
    )
}

pub fn derive_encrypted_torrent_cancelled(
    archive: &Path,
    source_urls: &[String],
    options: &crate::archive::Options,
    cancelled: &AtomicBool,
) -> Result<crate::resource_index::CatalogEntry> {
    ensure!(!cancelled.load(Ordering::Relaxed), "Derivation cancelled");
    let meta = {
        let file = crate::paths::open_regular_read(archive)?;
        file.metadata()?
    };
    let bytes = meta.len();
    ensure!(bytes > 0, "Empty archive has no torrent identity");
    let raw_name = archive
        .file_name()
        .and_then(|n| n.to_str())
        .context("Archive needs a UTF-8 file name")?;
    let name = crate::download::one_component(raw_name)?.to_owned();
    ensure!(safe_file_name(&name), "Unsafe archive file name");
    if crate::archive::is_archive_filename(archive) {
        crate::archive::verify(archive, archive, options, cancelled)?;
    }
    let sha256 = file_sha256_cancelled(archive, cancelled)?;
    let info_bytes = rebuild_encrypted_single_info(archive, &sha256, cancelled)?;
    let info_hash = format!("{:x}", sha1::Sha1::digest(&info_bytes));
    let opaque_name = opaque_torrent_name(&sha256)?;
    let torrent_info = base64_encode(&info_bytes);
    let magnet = format!("magnet:?xt=urn:btih:{info_hash}&dn={opaque_name}");
    let urls = crate::resource_index::normalize_source_urls(source_urls);
    let mut url_hashes = Vec::new();
    for u in &urls {
        url_hashes.extend(crate::resource_index::url_hash_candidates(u));
    }
    url_hashes.sort();
    url_hashes.dedup();
    Ok(crate::resource_index::CatalogEntry {
        sha256,
        bytes,
        name,
        info_hash,
        magnet,
        torrent_info,
        urls,
        url_hashes,
        primary: true,
        encrypted: true,
        version: None,
        file_id: None,
        uploaded_at: None,
    })
}

fn apply_ctr_at_offset(cipher: &([u8; 32], [u8; 16]), offset: u64, buf: &mut [u8]) -> Result<()> {
    use aes::cipher::{KeyIvInit, StreamCipher, StreamCipherSeek, generic_array::GenericArray};
    let mut ctr = ctr::Ctr128BE::<aes::Aes256>::new(
        GenericArray::from_slice(&cipher.0),
        GenericArray::from_slice(&cipher.1),
    );
    ctr.try_seek(offset)
        .map_err(|error| anyhow::anyhow!("CTR seek failed at offset {offset}: {error}"))?;
    ctr.apply_keystream(buf);
    Ok(())
}

fn file_sha256(path: &Path) -> Result<String> {
    let mut file = File::open(path)?;
    let mut hash = Sha256::new();
    std::io::copy(&mut file, &mut hash)?;
    Ok(format!("{:x}", hash.finalize()))
}

fn file_sha256_cancelled(path: &Path, cancelled: &AtomicBool) -> Result<String> {
    let mut file = crate::paths::open_regular_read(path)?;
    let mut hash = Sha256::new();
    let mut block = [0u8; 64 * 1024];
    loop {
        ensure!(
            !cancelled.load(Ordering::Relaxed),
            "Sharing preparation cancelled"
        );
        let count = file.read(&mut block)?;
        if count == 0 {
            return Ok(format!("{:x}", hash.finalize()));
        }
        hash.update(&block[..count]);
    }
}

// ---------------------------------------------------------------------------
// Proxied peer acquisition (plan task P1).
//
// Everything below runs BitTorrent only through a health-checked SOCKS5 proxy.
// A proxied session never has a listener (so no uTP socket and no UPnP), never
// runs DHT or local service discovery, and never announces to UDP trackers.
// Without a working proxy no session is built at all, so no peer socket opens.
// The legacy `fetch` and `seed` above keep their direct behavior; the CLI only
// reaches them through the explicit `--no-proxy` flag.
// ---------------------------------------------------------------------------

/// One-line disclosure for Settings and About.
pub const SHARING_DISCLOSURE: &str = "ModSync shares mod files with other users over BitTorrent, through a public proxy. Turn this off in Settings.";

/// Default public SOCKS5 list (only used when explicitly configured).
pub const DEFAULT_PROXY_LIST_URL: &str =
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt";

/// Built-in public BitTorrent bootstrap trackers (HTTPS, HTTP, and UDP).
pub const DEFAULT_BOOTSTRAP_TRACKERS: [&str; 10] = [
    "https://tracker.aburaya.live:443/announce",
    "https://track3r.site:443/announce",
    "https://tracker.pmman.tech:443/announce",
    "http://tracker.opentrackr.org:1337/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.stealth.si:80/announce",
    "udp://explodie.org:6969/announce",
    "udp://exodus.desync.com:6969/announce",
];

/// Default tracker lists: ngosang/trackerslist subsets (best, UDP, HTTP, HTTPS).
pub const DEFAULT_TRACKER_LIST_URLS: [&str; 4] = [
    "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt",
    "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_all_udp.txt",
    "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_all_http.txt",
    "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_all_https.txt",
];

/// Default upload cap in KiB/s (0 or >16 MiB/s keeps peer uploads fast).
pub const DEFAULT_UPLOAD_KIBPS: u32 = 10_240;

/// librqbit uploads 16 KiB blocks, and its rate limiter rejects a block larger
/// than one second of quota. A lower cap would drop every upload request.
pub const MIN_UPLOAD_BPS: u32 = 16 * 1024;

/// Most proxies tried for one target before the peer step gives up.
pub const DEFAULT_MAX_PROXY_ATTEMPTS: usize = 5;

const LIST_BYTES_LIMIT: u64 = 4 * 1024 * 1024;
const DIRECT_STALL_TIMEOUT: Duration = Duration::from_secs(30);
const I2P_STALL_TIMEOUT: Duration = Duration::from_secs(300);
const MAX_TRACKERS: usize = 64;

/// How peer transfers relate to host downloads (`peerMode`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub enum PeerMode {
    Off,
    Race,
    #[default]
    Fallback,
}

/// Peer settings as stored in `settings.json`. Sharing is on by default.
#[derive(Clone, Debug)]
pub struct PeerSettings {
    /// `peerSharing`: the off-switch for every peer socket. Default on.
    pub sharing: bool,
    /// `peerKeepSharing`: share finished, verified downloads. Default on.
    pub keep_sharing: bool,
    /// `peerUploadWhileDownloading`: upload pieces during a peer download.
    /// Default on.
    pub upload_while_downloading: bool,
    /// `peerUploadKiBps`: upload cap.
    pub upload_kibps: u32,
    /// `peerMode`. Default `Fallback` (P2P first, direct host fallback).
    pub mode: PeerMode,
    /// `peerProxies`: explicit `socks5://ip:port` endpoints (empty = direct BitTorrent).
    pub proxies: Vec<String>,
    /// `peerProxyListUrl`: optional public SOCKS5 list. `None` (default) uses direct BitTorrent.
    pub proxy_list_url: Option<String>,
    /// `peerTrackerListUrl`: tracker list URLs (string or array).
    pub tracker_list_urls: Vec<String>,
    /// `peerExtraPeers`: user-entered peers.
    pub extra_peers: Vec<String>,
    /// `peerTrackers`: user-entered trackers.
    pub trackers: Vec<String>,
}

impl Default for PeerSettings {
    fn default() -> Self {
        Self {
            sharing: true,
            keep_sharing: true,
            upload_while_downloading: true,
            upload_kibps: DEFAULT_UPLOAD_KIBPS,
            mode: PeerMode::Fallback,
            proxies: Vec::new(),
            proxy_list_url: None,
            tracker_list_urls: DEFAULT_TRACKER_LIST_URLS.map(str::to_owned).to_vec(),
            extra_peers: Vec::new(),
            trackers: Vec::new(),
        }
    }
}

impl PeerSettings {
    /// Completed-sharing bootstrap, gated before any list request. Each request
    /// has the existing 20-second bound; cancellation is checked between them.
    pub fn sharing_policy(
        &self,
        cache_dir: PathBuf,
        cancelled: &AtomicBool,
    ) -> Result<Option<PeerPolicy>> {
        if !self.sharing || !self.keep_sharing || self.mode == PeerMode::Off {
            return Ok(None);
        }
        let mut configured = self.clone();
        configured.tracker_list_urls.clear();
        for (index, url) in self.tracker_list_urls.iter().enumerate() {
            ensure!(
                !cancelled.load(Ordering::Relaxed),
                "Sharing bootstrap cancelled"
            );
            if let Ok(text) =
                fetch_list(url, &format!("peer-tracker-list-{index}"), Some(&cache_dir))
            {
                configured.trackers.extend(
                    text.lines()
                        .map(str::trim)
                        .filter(|line| !line.is_empty() && !line.starts_with('#'))
                        .map(str::to_owned),
                );
            }
        }
        ensure!(
            !cancelled.load(Ordering::Relaxed),
            "Sharing bootstrap cancelled"
        );
        Ok(configured.policy(Some(cache_dir)))
    }
    /// Read the `peer*` keys from a `settings.json` value. Missing or malformed
    /// keys keep their defaults.
    pub fn from_settings(settings: &serde_json::Value) -> Self {
        let mut out = Self::default();
        let Some(map) = settings.as_object() else {
            return out;
        };
        let get = |key: &str| {
            map.iter()
                .rev()
                .find(|(k, _)| k.eq_ignore_ascii_case(key))
                .map(|(_, v)| v)
        };
        let strings = |value: &serde_json::Value| -> Vec<String> {
            match value {
                serde_json::Value::String(s) => s
                    .split([',', '\n'])
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned)
                    .collect(),
                serde_json::Value::Array(items) => items
                    .iter()
                    .filter_map(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(str::to_owned)
                    .collect(),
                _ => Vec::new(),
            }
        };
        // A case alias cannot turn an explicit off-switch back on. Malformed
        // values for either safety switch also fail closed.
        for (key, enabled) in [
            ("peerSharing", &mut out.sharing),
            ("peerKeepSharing", &mut out.keep_sharing),
        ] {
            for value in map
                .iter()
                .filter(|(stored, _)| stored.eq_ignore_ascii_case(key))
                .map(|(_, value)| value)
            {
                if value.as_bool() != Some(true) {
                    *enabled = false;
                }
            }
        }
        if let Some(v) = get("peerUploadWhileDownloading").and_then(|v| v.as_bool()) {
            out.upload_while_downloading = v;
        }
        if let Some(v) = get("peerUploadKiBps").and_then(|v| v.as_u64()) {
            out.upload_kibps = u32::try_from(v).unwrap_or(u32::MAX);
        }
        let modes: Vec<_> = map
            .iter()
            .filter(|(key, _)| key.eq_ignore_ascii_case("peerMode"))
            .map(|(_, value)| value.as_str().map(str::to_ascii_lowercase))
            .collect();
        if modes
            .iter()
            .any(|mode| !matches!(mode.as_deref(), Some("race" | "fallback")))
        {
            out.mode = PeerMode::Off;
        } else if modes.iter().any(|mode| mode.as_deref() == Some("fallback")) {
            out.mode = PeerMode::Fallback;
        } else if !modes.is_empty() {
            out.mode = PeerMode::Race;
        }
        if let Some(v) = get("peerProxies") {
            out.proxies = strings(v);
        }
        match get("peerProxyListUrl") {
            Some(serde_json::Value::Null) => out.proxy_list_url = None,
            Some(serde_json::Value::String(s)) => {
                out.proxy_list_url = (!s.trim().is_empty()).then(|| s.trim().to_owned())
            }
            _ => {}
        }
        match get("peerTrackerListUrl") {
            Some(serde_json::Value::Null) => out.tracker_list_urls.clear(),
            Some(v) => out.tracker_list_urls = strings(v),
            None => {}
        }
        if let Some(v) = get("peerExtraPeers") {
            out.extra_peers = strings(v);
        }
        if let Some(v) = get("peerTrackers") {
            out.trackers = strings(v);
        }
        out
    }

    /// The effective mode: `Off` when sharing is turned off.
    pub fn effective_mode(&self) -> PeerMode {
        if self.sharing {
            self.mode
        } else {
            PeerMode::Off
        }
    }

    /// Upload cap in bytes per second, clamped to what librqbit can honor.
    pub fn upload_bps(&self) -> Option<NonZeroU32> {
        NonZeroU32::new(self.upload_kibps.saturating_mul(1024).max(MIN_UPLOAD_BPS))
    }

    /// Build the policy for the acquisition path. Returns `None` when sharing
    /// is off: the caller must then open no peer socket and fetch no list.
    /// Tracker lists are fetched here, as data, over a direct HTTPS request.
    pub fn policy(&self, cache_dir: Option<PathBuf>) -> Option<PeerPolicy> {
        if !self.sharing || self.mode == PeerMode::Off {
            return None;
        }
        let share_root = cache_dir
            .as_ref()
            .map(|dir| dir.join("share"))
            .unwrap_or_else(default_share_root);
        let mut raw_trackers = self.trackers.clone();
        if !(allow_loopback_p2p() && !self.trackers.is_empty() && self.tracker_list_urls.is_empty())
        {
            raw_trackers.extend(DEFAULT_BOOTSTRAP_TRACKERS.iter().map(|s| (*s).to_owned()));
        }
        raw_trackers.extend(fetch_tracker_lists(
            &self.tracker_list_urls,
            cache_dir.as_deref(),
        ));
        let all_trackers = global_trackers(raw_trackers.clone());
        let http = http_trackers(raw_trackers);
        let direct = self.proxies.is_empty() && self.proxy_list_url.is_none();
        let extra_peers: Vec<SocketAddr> = self
            .extra_peers
            .iter()
            .filter_map(|p| p.parse().ok())
            .collect();
        let use_i2p = direct && use_i2p_transport(&extra_peers);
        Some(PeerPolicy {
            proxy: ProxyPool::new(
                self.proxies
                    .iter()
                    .filter_map(|p| parse_proxy_line(p))
                    .collect(),
                self.proxy_list_url.clone(),
                cache_dir,
            ),
            upload_while_downloading: self.upload_while_downloading,
            keep_sharing: self.keep_sharing,
            upload_bps: self.upload_bps(),
            trackers: http,
            all_trackers,
            extra_peers,
            stall_timeout: if use_i2p {
                I2P_STALL_TIMEOUT
            } else if direct {
                DIRECT_STALL_TIMEOUT
            } else {
                Duration::from_secs(120)
            },
            proxy_recheck_interval: Duration::from_secs(15),
            share_root,
        })
    }
}

/// Why a peer step did not run. The orchestrator can match on this with
/// `anyhow::Error::downcast_ref` instead of reading error text. Each case
/// means Peer failed closed and Origin should run as normal.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PeerUnavailable {
    /// No proxy passed the health check; no peer socket was opened.
    NoWorkingProxy,
    /// Neither an http(s) tracker nor a user peer is known; nothing to dial.
    NoPeerSource,
    /// No bytes or metadata arrived within the stall timeout.
    Stalled,
}

impl std::fmt::Display for PeerUnavailable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::NoWorkingProxy => "No working SOCKS5 proxy; peer download skipped",
            Self::NoPeerSource => "No HTTP(S) tracker or peer to ask; peer download skipped",
            Self::Stalled => "No peer sent data in time; peer download stopped",
        })
    }
}

impl std::error::Error for PeerUnavailable {}

/// A SOCKS5 endpoint that passed a health check. Only `ProxyPool` creates it,
/// so a proxied session cannot be built without one.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HealthyProxy(SocketAddr);

impl HealthyProxy {
    pub fn address(&self) -> SocketAddr {
        self.0
    }
    fn url(&self) -> String {
        format!("socks5://{}", self.0)
    }
}

/// Where a health check asks the proxy to connect: a tracker or a user peer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HealthTarget {
    pub host: String,
    pub port: u16,
}

impl HealthTarget {
    /// Targets taken from http(s) trackers, then from user peers.
    pub fn from_sources(trackers: &[String], peers: &[SocketAddr]) -> Vec<Self> {
        let mut targets: Vec<Self> = trackers
            .iter()
            .filter_map(|t| reqwest::Url::parse(t).ok())
            .filter_map(|u| {
                Some(Self {
                    host: u.host_str()?.trim_matches(['[', ']']).to_owned(),
                    port: u.port_or_known_default()?,
                })
            })
            .collect();
        targets.extend(peers.iter().map(|p| Self {
            host: p.ip().to_string(),
            port: p.port(),
        }));
        targets.dedup();
        targets
    }
}

fn allow_loopback_p2p() -> bool {
    std::env::var_os("MODSYNC_ALLOW_LOOPBACK_P2P").is_some()
}

/// Parse one proxy list line. Keeps `ip:port` and `socks5://ip:port` with a
/// literal IP. Drops http, https, socks4 and anything with a host name.
pub fn parse_proxy_line(line: &str) -> Option<SocketAddr> {
    let line = line.trim();
    if line.is_empty() || line.starts_with('#') {
        return None;
    }
    let rest = match line.split_once("://") {
        Some((scheme, rest)) if scheme.eq_ignore_ascii_case("socks5") => rest,
        Some(_) => return None,
        None => line,
    };
    rest.trim_end_matches('/')
        .parse::<SocketAddr>()
        .ok()
        .filter(|address| {
            is_global_ip(address.ip()) || (allow_loopback_p2p() && address.ip().is_loopback())
        })
}

fn is_global_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => {
            let octets = ip.octets();
            !(ip.is_unspecified()
                || ip.is_loopback()
                || ip.is_private()
                || ip.is_link_local()
                || ip.is_broadcast()
                || ip.is_multicast()
                || ip.is_documentation()
                || octets[0] == 0
                || (octets[0] == 100 && octets[1] & 0xc0 == 64))
        }
        IpAddr::V6(ip) => match ip.to_ipv4_mapped() {
            Some(mapped) => is_global_ip(IpAddr::V4(mapped)),
            None => {
                let first = ip.segments()[0];
                !(ip.is_unspecified()
                    || ip.is_loopback()
                    || ip.is_multicast()
                    || first & 0xfe00 == 0xfc00
                    || first & 0xffc0 == 0xfe80)
            }
        },
    }
}

fn tracker_host_is_global(tracker: &str) -> bool {
    reqwest::Url::parse(tracker)
        .ok()
        .and_then(|url| {
            url.host_str()
                .and_then(|host| host.trim_matches(['[', ']']).parse::<IpAddr>().ok())
        })
        .is_none_or(|ip| is_global_ip(ip) || (allow_loopback_p2p() && ip.is_loopback()))
}

/// Parse a whole proxy list, keeping order and dropping duplicates.
pub fn parse_proxy_list(text: &str) -> Vec<SocketAddr> {
    let mut seen = HashSet::new();
    text.lines()
        .filter_map(parse_proxy_line)
        .filter(|p| seen.insert(*p))
        .collect()
}

/// Explicit SOCKS5 endpoints plus a public list, health-checked and rotated.
/// The list is fetched lazily, only when no explicit proxy works, and at most
/// once per pool.
pub struct ProxyPool {
    explicit: Vec<SocketAddr>,
    list_url: Option<String>,
    cache_dir: Option<PathBuf>,
    listed: OnceLock<Vec<SocketAddr>>,
    bad: Mutex<HashSet<SocketAddr>>,
    pub max_attempts: usize,
    pub connect_timeout: Duration,
}

impl ProxyPool {
    pub fn new(
        explicit: Vec<SocketAddr>,
        list_url: Option<String>,
        cache_dir: Option<PathBuf>,
    ) -> Self {
        Self {
            explicit,
            list_url: list_url.filter(|u| !u.trim().is_empty()),
            cache_dir,
            listed: OnceLock::new(),
            bad: Mutex::new(HashSet::new()),
            max_attempts: DEFAULT_MAX_PROXY_ATTEMPTS,
            connect_timeout: Duration::from_secs(5),
        }
    }

    /// Mark a proxy as failed for the rest of this run.
    pub fn mark_bad(&self, proxy: HealthyProxy) {
        self.bad.lock().unwrap().insert(proxy.0);
    }

    fn is_bad(&self, proxy: SocketAddr) -> bool {
        self.bad.lock().unwrap().contains(&proxy)
    }

    fn listed(&self) -> &[SocketAddr] {
        self.listed.get_or_init(|| match &self.list_url {
            Some(url) => fetch_list(url, "peer-proxy-list", self.cache_dir.as_deref())
                .map(|text| parse_proxy_list(&text))
                .unwrap_or_default(),
            None => Vec::new(),
        })
    }

    /// Return the next proxy that completes a SOCKS5 CONNECT to one of
    /// `targets`. Proxies that fail are marked bad. At most `max_attempts`
    /// health checks run per call. With no target, nothing is contacted.
    pub fn next_healthy(&self, targets: &[HealthTarget]) -> Option<HealthyProxy> {
        self.next_healthy_cancelled(targets, &AtomicBool::new(false))
    }

    fn next_healthy_cancelled(
        &self,
        targets: &[HealthTarget],
        cancelled: &AtomicBool,
    ) -> Option<HealthyProxy> {
        if targets.is_empty() {
            return None;
        }
        let mut tried = 0;
        if cancelled.load(Ordering::Relaxed) {
            return None;
        }
        let explicit = self.explicit.clone();
        for proxy in explicit.into_iter().chain(self.listed().iter().copied()) {
            if cancelled.load(Ordering::Relaxed) {
                return None;
            }
            if tried >= self.max_attempts {
                break;
            }
            if self.is_bad(proxy) {
                continue;
            }
            tried += 1;
            if targets.iter().take(3).any(|t| {
                !cancelled.load(Ordering::Relaxed)
                    && socks5_connect_check(proxy, t, self.connect_timeout)
            }) {
                return Some(HealthyProxy(proxy));
            }
            self.bad.lock().unwrap().insert(proxy);
        }
        None
    }

    /// Recheck a proxy already in use.
    pub fn still_healthy(&self, proxy: HealthyProxy, targets: &[HealthTarget]) -> bool {
        targets
            .iter()
            .take(3)
            .any(|t| socks5_connect_check(proxy.0, t, self.connect_timeout))
    }
}

/// Do a SOCKS5 no-auth CONNECT to `target` through `proxy` and close it.
/// Returns true only when the proxy reports success.
pub fn socks5_connect_check(proxy: SocketAddr, target: &HealthTarget, timeout: Duration) -> bool {
    fn attempt(
        proxy: SocketAddr,
        target: &HealthTarget,
        timeout: Duration,
    ) -> std::io::Result<bool> {
        let deadline = std::time::Instant::now() + timeout;
        // Read until full or the deadline. A timed read can end early with
        // WouldBlock (for example when a debugger attaches a thread), so
        // retry until the deadline instead of failing the proxy.
        let read_full = |stream: &mut TcpStream, buffer: &mut [u8]| -> std::io::Result<()> {
            let mut filled = 0;
            while filled < buffer.len() {
                let left = deadline.saturating_duration_since(std::time::Instant::now());
                if left.is_zero() {
                    return Err(std::io::ErrorKind::TimedOut.into());
                }
                stream.set_read_timeout(Some(left))?;
                match stream.read(&mut buffer[filled..]) {
                    Ok(0) => return Err(std::io::ErrorKind::UnexpectedEof.into()),
                    Ok(count) => filled += count,
                    Err(error)
                        if matches!(
                            error.kind(),
                            std::io::ErrorKind::WouldBlock
                                | std::io::ErrorKind::TimedOut
                                | std::io::ErrorKind::Interrupted
                        ) => {}
                    Err(error) => return Err(error),
                }
            }
            Ok(())
        };
        let mut stream = TcpStream::connect_timeout(&proxy, timeout)?;
        stream.set_write_timeout(Some(timeout))?;
        stream.write_all(&[5, 1, 0])?;
        let mut reply = [0u8; 2];
        read_full(&mut stream, &mut reply)?;
        if reply != [5, 0] {
            return Ok(false);
        }
        let mut request = vec![5, 1, 0];
        match target.host.parse::<IpAddr>() {
            Ok(IpAddr::V4(ip)) => {
                request.push(1);
                request.extend(ip.octets());
            }
            Ok(IpAddr::V6(ip)) => {
                request.push(4);
                request.extend(ip.octets());
            }
            Err(_) => {
                let host = target.host.as_bytes();
                if host.is_empty() || host.len() > 255 {
                    return Ok(false);
                }
                request.push(3);
                request.push(host.len() as u8);
                request.extend(host);
            }
        }
        request.extend(target.port.to_be_bytes());
        stream.write_all(&request)?;
        let mut head = [0u8; 4];
        read_full(&mut stream, &mut head)?;
        Ok(head[0] == 5 && head[1] == 0)
    }
    attempt(proxy, target, timeout).unwrap_or(false)
}

/// Keep only http(s) trackers, trimmed and deduplicated in order.
pub fn http_trackers(trackers: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut seen = HashSet::new();
    trackers
        .into_iter()
        .map(|t| t.trim().to_owned())
        .filter(|t| {
            reqwest::Url::parse(t)
                .map(|u| matches!(u.scheme(), "http" | "https") && u.host_str().is_some())
                .unwrap_or(false)
        })
        .filter(|t| seen.insert(t.clone()))
        .collect()
}

/// Keep global http(s) and udp trackers, trimmed, deduplicated in order, and capped.
pub fn global_trackers(trackers: impl IntoIterator<Item = String>) -> Vec<String> {
    let mut seen = HashSet::new();
    trackers
        .into_iter()
        .map(|t| t.trim().to_owned())
        .filter(|t| {
            reqwest::Url::parse(t)
                .map(|u| {
                    matches!(u.scheme(), "http" | "https" | "udp")
                        && u.host_str().is_some()
                        && tracker_host_is_global(t)
                })
                .unwrap_or(false)
        })
        .filter(|t| seen.insert(t.clone()))
        .take(MAX_TRACKERS)
        .collect()
}

/// Fetch tracker lists as data and return their lines. Failures fall back to
/// the cached copy, then to nothing.
pub fn fetch_tracker_lists(urls: &[String], cache_dir: Option<&Path>) -> Vec<String> {
    urls.iter()
        .enumerate()
        .filter_map(|(i, url)| fetch_list(url, &format!("peer-tracker-list-{i}"), cache_dir).ok())
        .flat_map(|text| {
            text.lines()
                .map(str::trim)
                .filter(|l| !l.is_empty() && !l.starts_with('#'))
                .map(str::to_owned)
                .collect::<Vec<_>>()
        })
        .collect()
}

#[derive(serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct ListCache {
    url: String,
    fetched_at: String,
    body: String,
}

/// Fetch a small text list over http(s) (or read a `file://` URL). A good
/// fetch is cached under `cache_dir`; a failed one falls back to that cache
/// if it was for the same URL.
fn fetch_list(url: &str, cache_name: &str, cache_dir: Option<&Path>) -> Result<String> {
    let cache = cache_dir.map(|d| d.join(format!("{cache_name}.json")));
    let fetched = (|| -> Result<String> {
        let parsed = reqwest::Url::parse(url).context("Invalid list URL")?;
        match parsed.scheme() {
            "file" => {
                let path = parsed
                    .to_file_path()
                    .map_err(|_| anyhow::anyhow!("Invalid file URL"))?;
                ensure!(
                    std::fs::metadata(&path)?.is_file(),
                    "List source must be a regular file"
                );
                let mut text = String::new();
                File::open(path)?
                    .take(LIST_BYTES_LIMIT)
                    .read_to_string(&mut text)?;
                Ok(text)
            }
            "http" | "https" => {
                // No system or environment proxy: list fetches are direct
                // requests for public data, and ALL_PROXY/HTTPS_PROXY must not
                // silently reroute them.
                let client = reqwest::blocking::Client::builder()
                    .use_rustls_tls()
                    .no_proxy()
                    .user_agent(concat!("ModSync/", env!("CARGO_PKG_VERSION")))
                    .timeout(Duration::from_secs(8))
                    .build()?;
                let response = client.get(parsed).send()?.error_for_status()?;
                let mut text = String::new();
                response.take(LIST_BYTES_LIMIT).read_to_string(&mut text)?;
                Ok(text)
            }
            other => anyhow::bail!("Unsupported list URL scheme {other}"),
        }
    })();
    match (fetched, cache) {
        (Ok(body), Some(cache)) => {
            let record = ListCache {
                url: url.to_owned(),
                fetched_at: chrono::Utc::now().to_rfc3339(),
                body: body.clone(),
            };
            if let Some(parent) = cache.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            if let Ok(json) = serde_json::to_vec(&record) {
                let _ = crate::recovery::atomic_write(&cache, &json);
            }
            Ok(body)
        }
        (Ok(body), None) => Ok(body),
        (Err(error), Some(cache)) => std::fs::read(&cache)
            .ok()
            .and_then(|bytes| serde_json::from_slice::<ListCache>(&bytes).ok())
            .filter(|record| record.url == url)
            .map(|record| record.body)
            .ok_or(error),
        (Err(error), None) => Err(error),
    }
}

/// An authored magnet reduced to what a proxied session may use.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SanitizedMagnet {
    /// Rebuilt magnet: `xt`, `dn` and http(s) `tr` only.
    pub uri: String,
    /// Lower-case hex BTv1 infohash.
    pub info_hash: String,
    pub name: Option<String>,
    /// http(s) trackers only: the set a proxied session may use.
    pub trackers: Vec<String>,
    /// Every `tr=` in the magnet, UDP included. Only the direct path uses it.
    pub all_trackers: Vec<String>,
}

/// Rebuild a magnet from its BTv1 `xt`, its `dn`, and http(s) trackers from
/// the magnet plus `extra_trackers`. Everything else is dropped, including
/// UDP trackers, `x.pe` peer hints and web seeds, so a guide cannot choose
/// endpoints the client dials outside the tracker set. Magnet trackers with
/// a host name are kept only if `extra_trackers` also lists them, so no
/// guide-chosen name reaches the local resolver. `all_trackers` keeps every
/// `tr=` for the direct path.
pub fn sanitize_magnet(magnet: &str, extra_trackers: &[String]) -> Result<SanitizedMagnet> {
    ensure!(magnet.starts_with("magnet:?"), "A magnet URI is required");
    let parsed = reqwest::Url::parse(magnet).context("Invalid magnet URI")?;
    let mut info_hash = None;
    let mut name = None;
    let mut trackers = Vec::new();
    for (key, value) in parsed.query_pairs() {
        match key.as_ref() {
            "xt" => {
                if let Some(hash) = value.strip_prefix("urn:btih:") {
                    ensure!(
                        hash.len() == 40 && hash.bytes().all(|b| b.is_ascii_hexdigit()),
                        "The magnet needs a 40-digit hex BTv1 infohash"
                    );
                    let hash = hash.to_ascii_lowercase();
                    ensure!(
                        info_hash.as_ref().is_none_or(|existing| *existing == hash),
                        "The magnet has conflicting BTv1 infohashes"
                    );
                    info_hash = Some(hash);
                }
            }
            "dn" if !value.is_empty() => name = Some(value.into_owned()),
            "tr" => trackers.push(value.into_owned()),
            _ => {}
        }
    }
    let info_hash = info_hash.context("The magnet needs a BTv1 infohash")?;
    trackers.retain(|tracker| tracker_host_is_global(tracker));
    let mut all_raw = trackers.clone();
    all_raw.extend(extra_trackers.iter().cloned());
    let all_trackers = global_trackers(all_raw);
    // A guide-authored tracker host name would be resolved by the user's
    // own DNS resolver (reqwest resolves `socks5://` proxy targets locally),
    // telling it which guide resource is being fetched. Keep magnet trackers
    // only when the host is a literal IP, or when the same tracker is in the
    // fetched public list or the user's own trackers.
    trackers.retain(|tracker| {
        reqwest::Url::parse(tracker).is_ok_and(|url| {
            url.host_str()
                .is_some_and(|host| host.trim_matches(['[', ']']).parse::<IpAddr>().is_ok())
        }) || extra_trackers.iter().any(|t| t.trim() == tracker.trim())
    });
    trackers.extend(extra_trackers.iter().cloned());
    let trackers = http_trackers(trackers);
    let mut uri = reqwest::Url::parse("magnet:?").unwrap();
    {
        let mut query = uri.query_pairs_mut();
        query.append_pair("xt", &format!("urn:btih:{info_hash}"));
        if let Some(name) = &name {
            query.append_pair("dn", name);
        }
        for tracker in &trackers {
            query.append_pair("tr", tracker);
        }
    }
    Ok(SanitizedMagnet {
        uri: uri.to_string(),
        info_hash,
        name,
        trackers,
        all_trackers,
    })
}

/// Standard base64 (RFC 4648) with padding, for `TorrentInfo`.
pub fn base64_encode(bytes: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let b = [
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        for (i, shift) in [18, 12, 6, 0].into_iter().enumerate() {
            if i <= chunk.len() {
                out.push(TABLE[((n >> shift) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// Decode standard or URL-safe base64. Whitespace and padding are ignored.
pub fn base64_decode(text: &str) -> Result<Vec<u8>> {
    let mut out = Vec::with_capacity(text.len() * 3 / 4);
    let mut buffer = 0u32;
    let mut bits = 0;
    for byte in text.bytes() {
        let value = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'+' | b'-' => 62,
            b'/' | b'_' => 63,
            b'=' | b' ' | b'\n' | b'\r' | b'\t' => continue,
            _ => anyhow::bail!("TorrentInfo is not base64"),
        };
        buffer = (buffer << 6) | u32::from(value);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((buffer >> bits) as u8);
        }
    }
    Ok(out)
}

/// A file name that is safe to create inside a ModSync folder: one path
/// component, no separators, no drive or parent references.
fn safe_file_name(name: &str) -> bool {
    // One component that passes the literal name rules (`paths::literal_relative`,
    // as `download::one_component`): no separators, `..`, drive colons, trailing dots
    // or spaces, `*` or `?`, or Windows reserved names such as CON.zip, on every host.
    // `[` and `]` are ordinary characters.
    !name.is_empty()
        && name.len() <= 255
        && !name.contains(['/', '\\'])
        && crate::paths::literal_relative(name)
            .is_ok_and(|path| path.as_os_str() == std::ffi::OsStr::new(name))
}

/// An authored info dictionary that matched its magnet.
#[derive(Debug, Clone)]
pub struct CheckedInfo {
    /// The single file's name from the info dictionary.
    pub name: String,
    pub length: u64,
    /// A minimal .torrent (`d4:info<info>e`) for librqbit's add-from-bytes path.
    torrent: Vec<u8>,
}

/// Check an authored `TorrentInfo` (bencoded info dictionary) against the
/// magnet's BTv1 infohash. It must describe exactly one file with a safe
/// name, a nonzero length and `PIECE_LENGTH` pieces, fit in the info size
/// cap, and must not be a private torrent.
pub fn check_torrent_info(info: &[u8], info_hash: &str) -> Result<CheckedInfo> {
    ensure!(
        info.len() <= crate::peer_sharing::MAX_INFO,
        "TorrentInfo is larger than {} bytes",
        crate::peer_sharing::MAX_INFO
    );
    let actual = format!("{:x}", sha1::Sha1::digest(info));
    ensure!(
        actual.eq_ignore_ascii_case(info_hash),
        "TorrentInfo hashes to {actual}, not the magnet's {info_hash}"
    );
    let mut torrent = b"d4:info".to_vec();
    torrent.extend_from_slice(info);
    torrent.push(b'e');
    let parsed = librqbit::torrent_from_bytes(&torrent)
        .map_err(|error| anyhow::anyhow!("TorrentInfo is not a valid info dictionary: {error}"))?;
    // librqbit identifies the torrent by the SHA-1 of the parsed info span,
    // which can differ from the raw input (for example trailing bytes).
    ensure!(
        parsed.info_hash.as_string().eq_ignore_ascii_case(info_hash),
        "TorrentInfo parses to infohash {}, not the magnet's {info_hash}",
        parsed.info_hash.as_string()
    );
    let data = &parsed.info.data;
    ensure!(
        data.files.is_none(),
        "ModSync torrents must contain exactly one archive"
    );
    ensure!(!data.private, "Private torrents are not shared");
    ensure!(
        data.piece_length == PIECE_LENGTH,
        "ModSync torrents use {PIECE_LENGTH}-byte pieces"
    );
    let length = data.length.context("TorrentInfo has no file length")?;
    ensure!(length > 0, "TorrentInfo describes an empty file");
    let name = data
        .name
        .as_ref()
        .and_then(|n| std::str::from_utf8(n.as_ref()).ok())
        .context("TorrentInfo needs a UTF-8 file name")?
        .to_owned();
    ensure!(safe_file_name(&name), "TorrentInfo has an unsafe file name");
    Ok(CheckedInfo {
        name,
        length,
        torrent,
    })
}

/// The authored identity of one archive: its `Magnet`, and optionally its
/// `TorrentInfo`. With the info dictionary the client adds the torrent from
/// metadata, so it is known to the session (and accepts peers) at once.
#[derive(Debug, Clone, Copy)]
pub struct AuthoredTorrent<'a> {
    pub magnet: &'a str,
    /// Decoded `TorrentInfo` bytes (see `base64_decode`).
    pub torrent_info: Option<&'a [u8]>,
}

/// Where sharing copies live when no profile directory is given.
pub fn default_share_root() -> PathBuf {
    crate::profiles::settings_directory(None)
        .map(|dir| dir.join("peer-share"))
        .unwrap_or_else(|_| std::env::temp_dir().join("modsync-peer-share"))
}

/// A private copy of a user's archive that the torrent engine may open for
/// writing. librqbit opens every served file read-write
/// (`storage/filesystem/fs.rs:161`), so it never gets the user's file. The
/// folder is removed when this is dropped.
struct ShareCopy {
    // Dropped first: the lock must be released (and the file closed) before
    // the folder is removed, or Windows refuses the delete.
    _owner: File,
    dir: tempfile::TempDir,
    path: PathBuf,
}

const SHARE_PREFIX: &str = ".modsync-share-";
const SHARE_OWNER: &str = ".modsync-share-owner";
const SHARE_ROOT_LOCK: &str = ".modsync-share.lock";

/// Hold the share root's lock while folders are created or swept, so a sweep
/// never sees a folder whose owner lock is not taken yet.
fn lock_share_root(root: &Path) -> Result<File> {
    lock_share_root_cancelled(root, &AtomicBool::new(false))
}

fn lock_share_root_cancelled(root: &Path, cancelled: &AtomicBool) -> Result<File> {
    use fs2::FileExt;
    std::fs::create_dir_all(root)?;
    let lock = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(root.join(SHARE_ROOT_LOCK))?;
    loop {
        ensure!(
            !cancelled.load(Ordering::Relaxed),
            "Sharing preparation cancelled"
        );
        match lock.try_lock_exclusive() {
            Ok(()) => break,
            Err(error)
                if error.kind() == std::io::ErrorKind::WouldBlock
                    || error.raw_os_error() == fs2::lock_contended_error().raw_os_error() =>
            {
                std::thread::sleep(Duration::from_millis(100))
            }
            Err(error) => return Err(error.into()),
        }
    }
    Ok(lock)
}

fn sweep_locked(root: &Path) -> usize {
    use fs2::FileExt;
    let Ok(entries) = std::fs::read_dir(root) else {
        return 0;
    };
    let mut removed = 0;
    for entry in entries.flatten() {
        let name = entry.file_name();
        if !name.to_string_lossy().starts_with(SHARE_PREFIX)
            || !entry.file_type().is_ok_and(|t| t.is_dir())
        {
            continue;
        }
        let owner = entry.path().join(SHARE_OWNER);
        // A live process holds its owner lock for as long as it shares. A
        // folder without an owner file cannot be mid-creation, because
        // creation holds the root lock that this sweep holds now.
        let stale = match OpenOptions::new().write(true).open(&owner) {
            Ok(file) => file.try_lock_exclusive().is_ok(),
            Err(error) => error.kind() == std::io::ErrorKind::NotFound,
        };
        if stale && std::fs::remove_dir_all(entry.path()).is_ok() {
            removed += 1;
        }
    }
    removed
}

/// Remove sharing folders left by processes that died (SIGKILL, power loss).
/// Folders of live processes, in this or another process, are kept.
pub fn sweep_stale_shares(root: &Path) -> Result<usize> {
    let _lock = lock_share_root(root)?;
    Ok(sweep_locked(root))
}

impl ShareCopy {
    /// Copy `archive` to `<root>/.modsync-share-*/<name>` and check the copy's
    /// SHA-256. Stale folders from dead processes are swept first. The
    /// folder carries an owner lock for as long as this value lives.
    /// Copies in bounded chunks and independently hashes the result. Returns `None` when
    /// the copy does not hash to `sha256`.
    fn create(archive: &Path, name: &str, root: &Path, sha256: &str) -> Result<Option<Self>> {
        Self::create_cancelled(archive, name, root, sha256, &AtomicBool::new(false))
    }

    fn create_cancelled(
        archive: &Path,
        name: &str,
        root: &Path,
        sha256: &str,
        cancelled: &AtomicBool,
    ) -> Result<Option<Self>> {
        use fs2::FileExt;
        ensure!(safe_file_name(name), "Unsafe torrent file name");
        let (owner, dir) = {
            let _root = lock_share_root_cancelled(root, cancelled)?;
            sweep_locked(root);
            let dir = tempfile::Builder::new()
                .prefix(SHARE_PREFIX)
                .tempdir_in(root)?;
            let owner = File::create(dir.path().join(SHARE_OWNER))?;
            owner.lock_exclusive()?;
            (owner, dir)
        };
        let path = dir.path().join(name);
        let copy = Self {
            _owner: owner,
            dir,
            path,
        };
        let path = &copy.path;
        let mut source = crate::paths::open_regular_read(archive)?;
        let mut target = File::create(path)?;
        let mut block = [0u8; 64 * 1024];
        loop {
            ensure!(
                !cancelled.load(Ordering::Relaxed),
                "Sharing preparation cancelled"
            );
            let count = source.read(&mut block)?;
            if count == 0 {
                break;
            }
            target.write_all(&block[..count])?;
        }
        drop(target);
        if !file_sha256_cancelled(path, cancelled)?.eq_ignore_ascii_case(sha256) {
            return Ok(None);
        }
        Ok(Some(copy))
    }
}

/// Everything a peer session needs. Built by `PeerSettings::policy` or by hand.
pub struct PeerPolicy {
    pub proxy: ProxyPool,
    /// Upload pieces while a peer download runs (default true).
    /// `false` sets librqbit's `disable_upload` on download sessions.
    pub upload_while_downloading: bool,
    /// Share finished, verified downloads (`peerKeepSharing`). When false,
    /// `share_verified*` returns `SharingOff` and opens nothing.
    pub keep_sharing: bool,
    /// Upload cap. Values under `MIN_UPLOAD_BPS` are raised to it.
    pub upload_bps: Option<NonZeroU32>,
    /// http(s) trackers for proxied mode: list-fetched plus user-entered.
    pub trackers: Vec<String>,
    /// All global http(s) and udp trackers used in direct mode.
    pub all_trackers: Vec<String>,
    /// User-entered peers only. Never from guides.
    pub extra_peers: Vec<SocketAddr>,
    /// Give up when no byte (or no metadata) arrives for this long.
    pub stall_timeout: Duration,
    /// Recheck the proxy in use this often; rotate when it fails.
    pub proxy_recheck_interval: Duration,
    /// ModSync-owned folder for sharing copies (see `ShareCopy`).
    pub share_root: PathBuf,
}

impl PeerPolicy {
    pub fn is_direct(&self) -> bool {
        self.proxy.explicit.is_empty() && self.proxy.list_url.is_none()
    }

    fn capped_upload(&self) -> Option<NonZeroU32> {
        self.upload_bps
            .map(|bps| bps.max(NonZeroU32::new(MIN_UPLOAD_BPS).unwrap()))
    }
}

/// Progress of a peer download.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PeerProgress {
    /// librqbit stats, polled every 100 ms. `peers` is the live peer count.
    Transferring {
        bytes: u64,
        total: Option<u64>,
        peers: Option<u32>,
        proxy: SocketAddr,
    },
    /// The proxy failed its recheck; the next one is being tried.
    ProxyRotated { from: SocketAddr },
    /// Bytes are complete; SHA-256 and archive checks are running.
    Verifying,
}

fn pause() -> Duration {
    Duration::from_millis(100)
}

/// Build the proxied session. Taking `HealthyProxy` means no session (and so
/// no socket, not even librqbit's always-bound UDP tracker socket) exists
/// until a proxy has passed a health check.
async fn proxied_session(
    root: PathBuf,
    proxy: HealthyProxy,
    trackers: &[String],
    upload_bps: Option<NonZeroU32>,
    disable_upload: bool,
) -> Result<std::sync::Arc<Session>> {
    Session::new_with_opts(
        root,
        librqbit::SessionOptions {
            disable_upload,
            dht: None,
            listen: None,
            connect: Some(librqbit::ConnectionOptions {
                proxy_url: Some(proxy.url()),
                enable_tcp: true,
                peer_opts: Some(sharing_peer_options()),
            }),
            disable_local_service_discovery: true,
            ipv4_only: true,
            persistence: None,
            fastresume: false,
            blocklist_url: None,
            allowlist_url: None,
            trackers: trackers
                .iter()
                .filter_map(|t| reqwest::Url::parse(t).ok())
                .collect(),
            ratelimits: librqbit::limits::LimitsConfig {
                upload_bps,
                download_bps: None,
            },
            ..Default::default()
        },
    )
    .await
}

enum AttemptEnd {
    Finished,
    ProxyFailed,
}

/// Download one authored archive from peers through a SOCKS5 proxy, then
/// verify and publish it exactly like `fetch`. Returns the verified SHA-256.
///
/// Fails closed with `PeerUnavailable` before any peer socket when there is
/// no tracker or peer to ask, or when no proxy passes its health check.
pub fn fetch_observed(
    magnet: &str,
    destination: &Path,
    sha256: &str,
    policy: &PeerPolicy,
    cancelled: &AtomicBool,
    options: &crate::archive::Options,
    on: impl FnMut(PeerProgress),
) -> Result<String> {
    fetch_authored(
        AuthoredTorrent {
            magnet,
            torrent_info: None,
        },
        destination,
        sha256,
        policy,
        cancelled,
        options,
        on,
    )
}

/// `fetch_observed` for an authored resource. With `TorrentInfo` the torrent
/// is added from its metadata: no magnet resolution, and other ModSync peers
/// can connect to it from the first second.
pub fn fetch_authored(
    authored: AuthoredTorrent<'_>,
    destination: &Path,
    sha256: &str,
    policy: &PeerPolicy,
    cancelled: &AtomicBool,
    options: &crate::archive::Options,
    mut on: impl FnMut(PeerProgress),
) -> Result<String> {
    let started = std::time::Instant::now();
    let mut bytes = 0;
    let result = fetch_authored_inner(
        authored,
        destination,
        sha256,
        policy,
        cancelled,
        options,
        |update| {
            if let PeerProgress::Transferring {
                bytes: observed, ..
            } = &update
            {
                bytes = bytes.max(*observed);
            }
            on(update);
        },
    );
    let error = result.as_ref().err().map(|error| format!("{error:#}"));
    crate::telemetry::global().record_download(
        &destination
            .file_name()
            .unwrap_or_default()
            .to_string_lossy(),
        result.is_ok(),
        started.elapsed(),
        bytes,
        Some("peer"),
        error.as_deref(),
    );
    result
}

fn fetch_authored_inner(
    authored: AuthoredTorrent<'_>,
    destination: &Path,
    sha256: &str,
    policy: &PeerPolicy,
    cancelled: &AtomicBool,
    options: &crate::archive::Options,
    mut on: impl FnMut(PeerProgress),
) -> Result<String> {
    ensure!(!destination.exists(), "Download destination already exists");
    ensure!(
        sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit()),
        "A 64-digit SHA-256 is required"
    );
    let magnet = sanitize_magnet(authored.magnet, &policy.trackers)?;
    let info = authored
        .torrent_info
        .map(|info| check_torrent_info(info, &magnet.info_hash))
        .transpose()?;
    let targets = HealthTarget::from_sources(&magnet.trackers, &policy.extra_peers);
    if targets.is_empty() {
        return Err(PeerUnavailable::NoPeerSource.into());
    }
    let parent = destination
        .parent()
        .context("Choose a destination folder")?;
    let download = tempfile::Builder::new()
        .prefix(".modsync-torrent-")
        .tempdir_in(parent)?;
    let mut attempts = 0;
    loop {
        ensure!(!cancelled.load(Ordering::Relaxed), "Download cancelled");
        attempts += 1;
        if attempts > policy.proxy.max_attempts {
            return Err(PeerUnavailable::NoWorkingProxy.into());
        }
        let Some(proxy) = policy.proxy.next_healthy(&targets) else {
            return Err(PeerUnavailable::NoWorkingProxy.into());
        };
        let runtime = tokio::runtime::Runtime::new()?;
        let end = runtime.block_on(async {
            let session = proxied_session(
                download.path().to_path_buf(),
                proxy,
                &magnet.trackers,
                policy.capped_upload(),
                !policy.upload_while_downloading,
            )
            .await?;
            let result = async {
                let options = || librqbit::AddTorrentOptions {
                    overwrite: true,
                    initial_peers: (!policy.extra_peers.is_empty())
                        .then(|| policy.extra_peers.clone()),
                    ..Default::default()
                };
                let handle = async {
                    let add = match &info {
                        Some(info) => AddTorrent::from_bytes(info.torrent.clone()),
                        None => AddTorrent::from_bytes(
                            resolve_checked_info(
                                &session,
                                AddTorrent::from_url(&magnet.uri),
                                options(),
                                &magnet.info_hash,
                                download.path(),
                            )
                            .await?
                            .torrent,
                        ),
                    };
                    session.add_torrent(add, Some(options())).await
                };
                // Magnet metadata resolution waits for a peer; bound it.
                let handle = tokio::select! {
                    added = handle => added?.into_handle().context("Torrent did not start")?,
                    _ = wait_for_cancel(cancelled) => anyhow::bail!("Download cancelled"),
                    _ = tokio::time::sleep(policy.stall_timeout) => {
                        return Err(PeerUnavailable::Stalled.into());
                    }
                    _ = watch_proxy(&policy.proxy, proxy, &targets, policy.proxy_recheck_interval) => {
                        return Ok(AttemptEnd::ProxyFailed);
                    }
                };
                let recheck = watch_proxy(
                    &policy.proxy,
                    proxy,
                    &targets,
                    policy.proxy_recheck_interval,
                );
                tokio::pin!(recheck);
                let mut last_activity = u64::MAX;
                let mut last_change = std::time::Instant::now();
                loop {
                    let stats = handle.stats();
                    if let Some(error) = &stats.error {
                        anyhow::bail!("Torrent failed: {error}");
                    }
                    let total = (stats.total_bytes > 0).then_some(stats.total_bytes);
                    on(PeerProgress::Transferring {
                        bytes: stats.progress_bytes,
                        total,
                        peers: stats.live.as_ref().map(|l| l.snapshot.peer_stats.live),
                        proxy: proxy.address(),
                    });
                    if stats.finished {
                        return Ok(AttemptEnd::Finished);
                    }
                    let fetched = stats
                        .live
                        .as_ref()
                        .map_or(0, |live| live.snapshot.fetched_bytes);
                    let activity = stats.progress_bytes.max(fetched);
                    if activity != last_activity {
                        last_activity = activity;
                        last_change = std::time::Instant::now();
                    } else if last_change.elapsed() >= policy.stall_timeout {
                        return Err(PeerUnavailable::Stalled.into());
                    }
                    tokio::select! {
                        _ = tokio::time::sleep(pause()) => {}
                        _ = wait_for_cancel(cancelled) => anyhow::bail!("Download cancelled"),
                        _ = &mut recheck => return Ok(AttemptEnd::ProxyFailed),
                    }
                }
            }
            .await;
            session.stop().await;
            result
        });
        drop(runtime);
        match end? {
            AttemptEnd::Finished => break,
            AttemptEnd::ProxyFailed => {
                policy.proxy.mark_bad(proxy);
                on(PeerProgress::ProxyRotated {
                    from: proxy.address(),
                });
            }
        }
    }
    on(PeerProgress::Verifying);
    let file = only_file(download.path())?;
    let torrent_name = info
        .as_ref()
        .map(|i| i.name.as_str())
        .or_else(|| file.file_name().and_then(|n| n.to_str()));
    let cipher = resolve_stream_cipher(&magnet.info_hash, sha256, torrent_name)?;
    publish_with_cipher(&file, destination, sha256, cipher, cancelled, options)?;
    Ok(sha256.to_ascii_lowercase())
}

/// Resolve when the proxy in use fails a periodic recheck.
async fn watch_proxy(
    pool: &ProxyPool,
    proxy: HealthyProxy,
    targets: &[HealthTarget],
    every: Duration,
) {
    loop {
        tokio::time::sleep(every).await;
        let ok = tokio::task::block_in_place(|| pool.still_healthy(proxy, targets));
        if !ok {
            return;
        }
    }
}

/// When `share_verified` stops. `None` means no limit on that axis.
#[derive(Debug, Clone, Copy)]
pub struct ShareUntil {
    pub max_duration: Option<Duration>,
    pub max_ratio: Option<f64>,
}

impl Default for ShareUntil {
    /// 24 hours or an upload ratio of 1.0, whichever comes first.
    fn default() -> Self {
        Self {
            max_duration: Some(Duration::from_secs(24 * 60 * 60)),
            max_ratio: Some(1.0),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub enum ShareStop {
    Ratio,
    Duration,
    Cancelled,
    FileChanged,
    NoWorkingProxy,
}

#[derive(Debug, Clone, PartialEq, serde::Serialize)]
#[serde(
    rename_all = "camelCase",
    rename_all_fields = "camelCase",
    tag = "outcome"
)]
pub enum ShareOutcome {
    /// "Keep sharing finished downloads" is off. Nothing was opened.
    SharingOff,
    /// The authored name is not a single safe file name. Nothing was shared.
    UnsafeName { name: String },
    /// The file (or its private copy) does not match the authored SHA-256.
    HashMismatch { expected: String, actual: String },
    /// The torrent built over this file does not have the authored infohash
    /// (another name, piece length or layout). Nothing was shared.
    IdentityMismatch { authored: String, rebuilt: String },
    /// Shared under the authored infohash until `reason`.
    Stopped {
        reason: ShareStop,
        info_hash: String,
        uploaded_bytes: u64,
        seconds: u64,
    },
}

/// Real transport events. Counters are cumulative across proxy rotations in
/// this invocation; preparation, verification and between-session gaps are excluded.
#[derive(Clone, Copy, Debug)]
pub enum ShareEvent {
    Started {
        listen_addr: Option<SocketAddr>,
    },
    Progress {
        uploaded_bytes: u64,
        active: Duration,
    },
}

/// Observed completed-sharing sibling; retains the original public wrapper and
/// outcome schema. Cancellation also covers hashing, copying and identity rebuild.
pub fn share_verified_authored_observed(
    archive: &Path,
    authored: AuthoredTorrent<'_>,
    sha256: &str,
    policy: &PeerPolicy,
    until: ShareUntil,
    cancelled: &AtomicBool,
    observe: impl FnMut(ShareEvent),
) -> Result<ShareOutcome> {
    if !policy.keep_sharing {
        return Ok(ShareOutcome::SharingOff);
    }
    ensure!(archive.is_file(), "Share archive does not exist");
    ensure!(
        sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit()),
        "A 64-digit SHA-256 is required"
    );
    ensure!(
        !cancelled.load(Ordering::Relaxed),
        "Sharing preparation cancelled"
    );
    // The no-info fallback reproduces the pinned engine's single-file layout,
    // but checks cancellation during reads instead of an unyielding async loop.
    // Its SHA-1 must still equal the authored magnet; it never authorizes a new swarm.
    let rebuilt;
    let authored = if authored.torrent_info.is_none() {
        let actual_sha = file_sha256_cancelled(archive, cancelled)?;
        if !actual_sha.eq_ignore_ascii_case(sha256) {
            return Ok(ShareOutcome::HashMismatch {
                expected: sha256.to_ascii_lowercase(),
                actual: actual_sha,
            });
        }
        let magnet = sanitize_magnet(authored.magnet, &[])?;
        let expected_opaque = opaque_torrent_name(sha256)?;
        rebuilt = if magnet
            .name
            .as_deref()
            .is_some_and(|n| n.eq_ignore_ascii_case(&expected_opaque))
        {
            rebuild_encrypted_single_info(archive, sha256, cancelled)?
        } else if magnet.name.is_none() {
            let encrypted = rebuild_encrypted_single_info(archive, sha256, cancelled)?;
            if format!("{:x}", sha1::Sha1::digest(&encrypted))
                .eq_ignore_ascii_case(&magnet.info_hash)
            {
                encrypted
            } else {
                let name = archive
                    .file_name()
                    .and_then(|n| n.to_str())
                    .context("Missing archive name")?;
                rebuild_single_info(archive, name, cancelled)?
            }
        } else {
            let name = magnet
                .name
                .as_deref()
                .or_else(|| archive.file_name()?.to_str())
                .context("Missing archive name")?;
            rebuild_single_info(archive, name, cancelled)?
        };
        let rebuilt_hash = format!("{:x}", sha1::Sha1::digest(&rebuilt));
        if !rebuilt_hash.eq_ignore_ascii_case(&magnet.info_hash) {
            return Ok(ShareOutcome::IdentityMismatch {
                authored: magnet.info_hash,
                rebuilt: rebuilt_hash,
            });
        }
        AuthoredTorrent {
            magnet: authored.magnet,
            torrent_info: Some(&rebuilt),
        }
    } else {
        authored
    };
    let transport = if policy.is_direct() {
        ShareTransport::Direct {
            upload_bps: policy.capped_upload(),
            share_root: &policy.share_root,
            trackers: &policy.all_trackers,
            allow_i2p: use_i2p_transport(&policy.extra_peers),
        }
    } else {
        ShareTransport::Proxied(policy)
    };
    share_authored_observed(
        archive, authored, sha256, transport, until, cancelled, observe,
    )
}

fn rebuild_single_info(path: &Path, name: &str, cancelled: &AtomicBool) -> Result<Vec<u8>> {
    rebuild_single_info_with_cipher(path, name, None, cancelled)
}

fn rebuild_single_info_with_cipher(
    path: &Path,
    name: &str,
    cipher: Option<([u8; 32], [u8; 16])>,
    cancelled: &AtomicBool,
) -> Result<Vec<u8>> {
    use aes::cipher::{KeyIvInit, StreamCipher, generic_array::GenericArray};
    ensure!(safe_file_name(name), "Unsafe torrent name");
    const PIECE: usize = PIECE_LENGTH as usize;
    let mut file = crate::paths::open_regular_read(path)?;
    let mut ctr = cipher.as_ref().map(|(key, iv)| {
        ctr::Ctr128BE::<aes::Aes256>::new(
            GenericArray::from_slice(key),
            GenericArray::from_slice(iv),
        )
    });
    let mut buffer = [0u8; 64 * 1024];
    let mut length = 0u64;
    let mut remaining = PIECE;
    let mut hash = sha1::Sha1::new();
    let mut pieces = Vec::new();
    loop {
        ensure!(
            !cancelled.load(Ordering::Relaxed),
            "Sharing identity rebuild cancelled"
        );
        let capacity = remaining.min(buffer.len());
        let read = file.read(&mut buffer[..capacity])?;
        if read == 0 {
            break;
        }
        if let Some(stream) = ctr.as_mut() {
            stream.apply_keystream(&mut buffer[..read]);
        }
        length += read as u64;
        remaining -= read;
        hash.update(&buffer[..read]);
        if remaining == 0 {
            pieces.extend_from_slice(&hash.finalize_reset());
            remaining = PIECE;
            ensure!(
                pieces.len() <= crate::peer_sharing::MAX_INFO,
                "Rebuilt torrent info exceeds size limit"
            );
        }
    }
    ensure!(length > 0, "Empty archive has no torrent identity");
    // Preserve the pinned librqbit 9.0.1 creator's final-piece behavior, including
    // its empty final checksum at an exact piece boundary. Hash comparison and
    // the engine's subsequent piece recheck still fail closed.
    if remaining > 0 && length > 0 {
        pieces.extend_from_slice(&hash.finalize());
    }
    let mut info = format!(
        "d6:lengthi{length}e4:name{}:{name}12:piece lengthi{PIECE}e6:pieces{}:",
        name.len(),
        pieces.len()
    )
    .into_bytes();
    info.extend_from_slice(&pieces);
    info.push(b'e');
    ensure!(
        info.len() <= crate::peer_sharing::MAX_INFO,
        "Rebuilt torrent info exceeds size limit"
    );
    Ok(info)
}

/// How a sharing session reaches peers.
#[derive(Clone, Copy)]
enum ShareTransport<'a> {
    /// Through a health-checked SOCKS5 proxy.
    Proxied(&'a PeerPolicy),
    /// Direct BitTorrent with listener and DHT (or built-in I2P overlay when enabled).
    Direct {
        upload_bps: Option<NonZeroU32>,
        share_root: &'a Path,
        trackers: &'a [String],
        allow_i2p: bool,
    },
}

/// Share one verified archive under its authored magnet, through the proxy.
/// See `share_verified_authored`.
pub fn share_verified(
    archive: &Path,
    magnet: &str,
    sha256: &str,
    policy: &PeerPolicy,
    until: ShareUntil,
    cancelled: &AtomicBool,
) -> Result<ShareOutcome> {
    share_verified_authored(
        archive,
        AuthoredTorrent {
            magnet,
            torrent_info: None,
        },
        sha256,
        policy,
        until,
        cancelled,
    )
}

/// Share one verified archive under its authored identity, through the proxy.
///
/// Never mints a torrent, and never hands the user's file to the torrent
/// engine. The archive is copied (reflink where possible) into a
/// ModSync-owned folder under the authored name: the `TorrentInfo` name, else
/// the magnet's `dn`, else the local name. The copy must hash to `sha256`.
/// With `TorrentInfo` that dictionary is served as is; otherwise the torrent
/// is rebuilt over the copy and must give the authored infohash. librqbit's
/// recheck must then find every piece. Stops at the first `until` limit, on
/// `cancelled`, or when the user's file changes or disappears; the copy is
/// deleted on every exit. The caller sets `cancelled` before an install
/// reads the file.
pub fn share_verified_authored(
    archive: &Path,
    authored: AuthoredTorrent<'_>,
    sha256: &str,
    policy: &PeerPolicy,
    until: ShareUntil,
    cancelled: &AtomicBool,
) -> Result<ShareOutcome> {
    if !policy.keep_sharing {
        return Ok(ShareOutcome::SharingOff);
    }
    let policy_ref = if policy.is_direct() {
        None
    } else {
        Some(policy)
    };
    let transport = match policy_ref {
        None => ShareTransport::Direct {
            upload_bps: policy.capped_upload(),
            share_root: &policy.share_root,
            trackers: &policy.all_trackers,
            allow_i2p: use_i2p_transport(&policy.extra_peers),
        },
        Some(p) => ShareTransport::Proxied(p),
    };
    share_authored(
        archive,
        authored,
        sha256,
        transport,
        until,
        cancelled,
        |_| {},
    )
}

fn file_stamp(path: &Path) -> Option<(u64, std::time::SystemTime)> {
    let meta = std::fs::metadata(path).ok()?;
    Some((meta.len(), meta.modified().ok()?))
}

fn share_authored(
    archive: &Path,
    authored: AuthoredTorrent<'_>,
    sha256: &str,
    transport: ShareTransport<'_>,
    until: ShareUntil,
    cancelled: &AtomicBool,
    mut on_started: impl FnMut(Option<SocketAddr>),
) -> Result<ShareOutcome> {
    share_authored_observed(
        archive,
        authored,
        sha256,
        transport,
        until,
        cancelled,
        |event| {
            if let ShareEvent::Started { listen_addr } = event {
                on_started(listen_addr);
            }
        },
    )
}

fn share_authored_observed(
    archive: &Path,
    authored: AuthoredTorrent<'_>,
    sha256: &str,
    transport: ShareTransport<'_>,
    until: ShareUntil,
    cancelled: &AtomicBool,
    mut observe: impl FnMut(ShareEvent),
) -> Result<ShareOutcome> {
    ensure!(archive.is_file(), "Share archive does not exist");
    ensure!(
        sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit()),
        "A 64-digit SHA-256 is required"
    );
    let extra: &[String] = match transport {
        ShareTransport::Proxied(policy) => &policy.trackers,
        ShareTransport::Direct { trackers, .. } => trackers,
    };
    let magnet = sanitize_magnet(authored.magnet, extra)?;
    let info = match authored.torrent_info {
        Some(bytes) => match check_torrent_info(bytes, &magnet.info_hash) {
            Ok(info) => Some(info),
            Err(error) => {
                return Ok(ShareOutcome::IdentityMismatch {
                    authored: magnet.info_hash,
                    rebuilt: format!("TorrentInfo rejected: {error}"),
                });
            }
        },
        None => None,
    };
    let local_name = archive
        .file_name()
        .and_then(|n| n.to_str())
        .context("Share archive needs a UTF-8 file name")?;
    let name = match (&info, &magnet.name) {
        (Some(info), _) => info.name.clone(),
        (None, Some(dn)) => dn.clone(),
        (None, None) => local_name.to_owned(),
    };
    if !safe_file_name(&name) {
        return Ok(ShareOutcome::UnsafeName { name });
    }
    // Baseline of the user's file. Served strictly read-only via ReadOnlyFileStorageFactory
    // (zero disk duplication), so any modification after this point is external.
    let stamp = file_stamp(archive);
    let actual = file_sha256_cancelled(archive, cancelled)?;
    if !actual.eq_ignore_ascii_case(sha256) {
        return Ok(ShareOutcome::HashMismatch {
            expected: sha256.to_ascii_lowercase(),
            actual,
        });
    }
    if cancelled.load(Ordering::Relaxed) {
        return Ok(ShareOutcome::Stopped {
            reason: ShareStop::Cancelled,
            info_hash: magnet.info_hash,
            uploaded_bytes: 0,
            seconds: 0,
        });
    }
    let mut cipher = resolve_stream_cipher(&magnet.info_hash, sha256, Some(&name))?;
    let mut encrypted_rebuilt = None;
    if info.is_none() && cipher.is_none() && magnet.name.is_none() {
        let rebuilt = rebuild_encrypted_single_info(archive, sha256, cancelled)?;
        if format!("{:x}", sha1::Sha1::digest(&rebuilt)).eq_ignore_ascii_case(&magnet.info_hash) {
            cipher = Some(derive_p2p_cipher(sha256)?);
            encrypted_rebuilt = Some(rebuilt);
        }
    }
    let (checked_length, torrent_bytes): (u64, Vec<u8>) = match &info {
        Some(info) => (info.length, info.torrent.clone()),
        None if cipher.is_some() => {
            let rebuilt = match encrypted_rebuilt {
                Some(bytes) => bytes,
                None => rebuild_encrypted_single_info(archive, sha256, cancelled)?,
            };
            let checked = match check_torrent_info(&rebuilt, &magnet.info_hash) {
                Ok(checked) => checked,
                Err(_) => {
                    return Ok(ShareOutcome::IdentityMismatch {
                        authored: magnet.info_hash,
                        rebuilt: format!("{:x}", sha1::Sha1::digest(&rebuilt)),
                    });
                }
            };
            (checked.length, checked.torrent)
        }
        None => {
            let rebuilt = rebuild_single_info(archive, &name, cancelled)?;
            let checked = match check_torrent_info(&rebuilt, &magnet.info_hash) {
                Ok(checked) => checked,
                Err(_) => {
                    return Ok(ShareOutcome::IdentityMismatch {
                        authored: magnet.info_hash,
                        rebuilt: format!("{:x}", sha1::Sha1::digest(&rebuilt)),
                    });
                }
            };
            (checked.length, checked.torrent)
        }
    };
    let runtime = tokio::runtime::Runtime::new()?;
    let session_dir = tempfile::Builder::new()
        .prefix(".modsync-share-ro-")
        .tempdir()?;
    let folder = session_dir.path().to_path_buf();
    let fd_pool = Arc::new(ReadOnlyFdPool::new(8));
    let targets = match transport {
        ShareTransport::Proxied(policy) => {
            let targets = HealthTarget::from_sources(&magnet.trackers, &policy.extra_peers);
            if targets.is_empty() {
                return Err(PeerUnavailable::NoPeerSource.into());
            }
            targets
        }
        ShareTransport::Direct { .. } => Vec::new(),
    };
    let tracker_opt = match transport {
        ShareTransport::Proxied(_) => magnet.trackers.clone(),
        ShareTransport::Direct { .. } => magnet.all_trackers.clone(),
    };
    let mut active = Duration::ZERO;
    let mut uploaded_before = 0u64;
    let mut announced = false;
    let mut attempts = 0;
    loop {
        let proxy = match transport {
            ShareTransport::Proxied(policy) => {
                attempts += 1;
                let next = (attempts <= policy.proxy.max_attempts)
                    .then(|| policy.proxy.next_healthy_cancelled(&targets, cancelled))
                    .flatten();
                match next {
                    Some(proxy) => Some(proxy),
                    None if !announced => return Err(PeerUnavailable::NoWorkingProxy.into()),
                    None => {
                        return Ok(ShareOutcome::Stopped {
                            reason: ShareStop::NoWorkingProxy,
                            info_hash: magnet.info_hash,
                            uploaded_bytes: uploaded_before,
                            seconds: active.as_secs(),
                        });
                    }
                }
            }
            ShareTransport::Direct { .. } => None,
        };
        let announced = &mut announced;
        let observe = &mut observe;
        let mut transport_started = None;
        let mut last_uploaded = 0u64;
        let mut final_handle = None;
        let end = runtime.block_on(async {
            let mut active_trackers = tracker_opt.clone();
            let mut udp_discovered_peers = Vec::new();
            let (_i2p_guard, session) = match (transport, proxy) {
                (ShareTransport::Proxied(policy), Some(proxy)) => (
                    None,
                    proxied_session(
                        folder.clone(),
                        proxy,
                        &magnet.trackers,
                        policy.capped_upload(),
                        false,
                    )
                    .await?,
                ),
                (ShareTransport::Direct { upload_bps, share_root, allow_i2p, .. }, _) => {
                    if allow_i2p {
                        let netdb_dir = share_root.parent().map(|p| p.join("i2p-netdb"));
                        match crate::overlay_transport::I2pLoopbackBridge::start(netdb_dir).await {
                            Ok(bridge) => {
                                active_trackers = bridge.local_trackers().to_vec();
                                let sess = i2p_session_configured(
                                    folder.clone(),
                                    upload_bps,
                                    Some(sharing_peer_options()),
                                    false,
                                    None,
                                    &bridge,
                                )
                                .await?;
                                (Some(bridge), sess)
                            }
                            Err(_) if cipher.is_some() => {
                                active_trackers = http_trackers(tracker_opt.iter().cloned());
                                udp_discovered_peers =
                                    announce_udp_trackers_connected(&tracker_opt, &magnet.info_hash, 0).await;
                                let sess = outbound_clearnet_session(
                                    folder.clone(),
                                    &active_trackers,
                                    upload_bps,
                                    false,
                                    None,
                                )
                                .await?;
                                (None, sess)
                            }
                            Err(error) => return Err(error),
                        }
                    } else {
                        let _ = share_root;
                        (
                            None,
                            direct_session(
                                folder.clone(),
                                upload_bps,
                                Some(sharing_peer_options()),
                            )
                            .await?,
                        )
                    }
                }
                (ShareTransport::Proxied(_), None) => anyhow::bail!("No proxy"),
            };
            let result = async {
                let ro_storage = librqbit::storage::StorageFactoryExt::boxed(
                    ReadOnlyFileStorageFactory::new(
                        archive.to_path_buf(),
                        checked_length,
                        cipher,
                        fd_pool.clone(),
                    ),
                );
                let initial_peers = match transport {
                    ShareTransport::Proxied(policy) if !policy.extra_peers.is_empty() => {
                        Some(policy.extra_peers.clone())
                    }
                    ShareTransport::Direct { .. } if !udp_discovered_peers.is_empty() => {
                        Some(udp_discovered_peers)
                    }
                    _ => None,
                };
                let handle = session
                    .add_torrent(
                        AddTorrent::from_bytes(torrent_bytes.clone()),
                        Some(librqbit::AddTorrentOptions {
                            paused: true,
                            overwrite: true,
                            output_folder: Some(folder.to_string_lossy().into_owned()),
                            trackers: (!active_trackers.is_empty()).then_some(active_trackers.clone()),
                            storage_factory: Some(ro_storage),
                            initial_peers,
                            ..Default::default()
                        }),
                    )
                    .await?
                    .into_handle()
                    .context("Torrent did not start")?;
                final_handle = Some(handle.clone());
                // The paused add rechecks the read-only archive. Share only if every
                // piece is already present, so nothing is ever downloaded.
                loop {
                    let stats = handle.stats();
                    if let Some(error) = &stats.error {
                        anyhow::bail!("Torrent failed: {error}");
                    }
                    if !matches!(stats.state, librqbit::TorrentStatsState::Initializing { .. }) {
                        ensure!(
                            stats.finished && stats.progress_bytes == stats.total_bytes,
                            "The archive does not match the authored torrent pieces"
                        );
                        break;
                    }
                    tokio::select! {
                        _ = tokio::time::sleep(pause()) => {}
                        _ = wait_for_cancel(cancelled) => return Ok((ShareStop::Cancelled, 0, false)),
                    }
                }
                ensure!(!cancelled.load(Ordering::Relaxed), "Sharing preparation cancelled");
                session.unpause(&handle).await?;
                transport_started = Some(std::time::Instant::now());
                if !*announced {
                    *announced = true;
                    observe(ShareEvent::Started { listen_addr: session.listen_addr().map(|a| local_peer(a.port())) });
                }
                let total = handle.stats().total_bytes.max(1);
                let recheck = async {
                    match (transport, proxy) {
                        (ShareTransport::Proxied(policy), Some(proxy)) => {
                            watch_proxy(
                                &policy.proxy,
                                proxy,
                                &targets,
                                policy.proxy_recheck_interval,
                            )
                            .await
                        }
                        _ => std::future::pending().await,
                    }
                };
                tokio::pin!(recheck);
                let mut uploaded = 0;
                let mut ticks = 0u32;
                loop {
                    let stats = handle.stats();
                    uploaded = uploaded.max(stats.uploaded_bytes);
                    last_uploaded = uploaded;
                    let total_uploaded = uploaded_before.saturating_add(uploaded);
                    let elapsed = active + transport_started.map_or(Duration::ZERO, |started: std::time::Instant| started.elapsed());
                    observe(ShareEvent::Progress { uploaded_bytes: total_uploaded, active: elapsed });
                    if let Some(limit) = until.max_ratio
                        && total_uploaded as f64 / total as f64 >= limit
                    {
                        return Ok((ShareStop::Ratio, uploaded, false));
                    }
                    if let Some(limit) = until.max_duration
                        && elapsed >= limit
                    {
                        return Ok((ShareStop::Duration, uploaded, false));
                    }
                    ticks += 1;
                    if ticks.is_multiple_of(10) && file_stamp(archive) != stamp {
                        return Ok((ShareStop::FileChanged, uploaded, false));
                    }
                    tokio::select! {
                        _ = tokio::time::sleep(pause()) => {}
                        _ = wait_for_cancel(cancelled) => return Ok((ShareStop::Cancelled, uploaded, false)),
                        _ = &mut recheck => return Ok((ShareStop::NoWorkingProxy, uploaded, true)),
                    }
                }
            };
            let result = tokio::select! {
                result = result => result,
                _ = wait_for_cancel(cancelled) => Ok((ShareStop::Cancelled, 0, false)),
            };
            session.stop().await;
            if let Some(handle) = final_handle { last_uploaded = last_uploaded.max(handle.stats().uploaded_bytes); }
            if let Some(started) = transport_started {
                active += started.elapsed();
            }
            observe(ShareEvent::Progress { uploaded_bytes: uploaded_before.saturating_add(last_uploaded), active });
            result.map(|(reason, uploaded, rotate)| (reason, uploaded.max(last_uploaded), rotate))
        });
        let (reason, uploaded, rotate) = end?;
        uploaded_before += uploaded;
        if rotate && let (ShareTransport::Proxied(policy), Some(proxy)) = (transport, proxy) {
            policy.proxy.mark_bad(proxy);
            continue;
        }
        drop(runtime);
        drop(session_dir);
        return Ok(ShareOutcome::Stopped {
            reason,
            info_hash: magnet.info_hash,
            uploaded_bytes: uploaded_before,
            seconds: active.as_secs(),
        });
    }
}

/// The `Peer` acquisition source. The orchestrator wraps these inherent
/// methods in its `Acquire` implementation.
pub struct PeerSource {
    policy: PeerPolicy,
}

impl PeerSource {
    pub fn new(policy: PeerPolicy) -> Self {
        Self { policy }
    }

    pub fn policy(&self) -> &PeerPolicy {
        &self.policy
    }

    /// Fetch through the proxy. See `fetch_authored`.
    pub fn acquire(
        &self,
        authored: AuthoredTorrent<'_>,
        sha256: &str,
        destination: &Path,
        cancelled: &AtomicBool,
        options: &crate::archive::Options,
        on: impl FnMut(PeerProgress),
    ) -> Result<String> {
        fetch_authored(
            authored,
            destination,
            sha256,
            &self.policy,
            cancelled,
            options,
            on,
        )
    }

    /// Share a verified archive under its authored identity. See
    /// `share_verified_authored`.
    pub fn share(
        &self,
        archive: &Path,
        authored: AuthoredTorrent<'_>,
        sha256: &str,
        until: ShareUntil,
        cancelled: &AtomicBool,
    ) -> Result<ShareOutcome> {
        share_verified_authored(archive, authored, sha256, &self.policy, until, cancelled)
    }
}

// ---------------------------------------------------------------------------
// CLI entry points for `torrent-download` and `torrent-seed`.
// ---------------------------------------------------------------------------

/// Proxy and list options shared by the torrent CLI verbs.
#[derive(Debug, Clone, Default)]
pub struct CliProxyOptions {
    /// `--no-proxy`: the direct legacy path. Peers see the user's IP.
    pub no_proxy: bool,
    /// `--peer-proxy`: explicit SOCKS5 endpoints.
    pub proxies: Vec<String>,
    /// `--peer-proxy-list-url`. `None` means the default list; empty disables.
    pub proxy_list_url: Option<String>,
    /// `--tracker-list-url`. Empty means the default ngosang lists.
    pub tracker_list_urls: Vec<String>,
    /// `--upload-kibps`. `None` means the default 100 KiB/s.
    pub upload_kibps: Option<u32>,
    /// `--no-upload-while-downloading`.
    pub no_upload_while_downloading: bool,
    /// `--share-hours`: stop sharing an authored archive after this long.
    /// `None` means 24; 0 means no limit.
    pub share_hours: Option<f64>,
    /// `--share-ratio`: stop at this upload ratio. `None` means 1.0; 0 means
    /// no limit.
    pub share_ratio: Option<f64>,
}

fn cli_cache_dir() -> Option<PathBuf> {
    crate::profiles::settings_directory(None)
        .ok()
        .map(|d| d.join("peer-cache"))
}

impl CliProxyOptions {
    fn upload_bps(&self) -> Option<NonZeroU32> {
        let kibps = self.upload_kibps.unwrap_or(DEFAULT_UPLOAD_KIBPS);
        NonZeroU32::new(kibps.saturating_mul(1024).max(MIN_UPLOAD_BPS))
    }

    /// The plan's stop rules (24 h, ratio 1.0), overridable; 0 disables one.
    fn share_until(&self) -> ShareUntil {
        let defaults = ShareUntil::default();
        ShareUntil {
            max_duration: match self.share_hours {
                None => defaults.max_duration,
                Some(h) if h > 0.0 => Some(Duration::from_secs_f64(h * 3600.0)),
                Some(_) => None,
            },
            max_ratio: match self.share_ratio {
                None => defaults.max_ratio,
                Some(r) if r > 0.0 => Some(r),
                Some(_) => None,
            },
        }
    }

    fn policy(
        &self,
        extra_trackers: Vec<String>,
        extra_peers: Vec<SocketAddr>,
    ) -> Result<PeerPolicy> {
        let mut proxies = Vec::new();
        for proxy in &self.proxies {
            proxies.push(parse_proxy_line(proxy).with_context(|| {
                format!("--peer-proxy must be socks5://IP:PORT with a literal global IP: {proxy}")
            })?);
        }
        let list_url = match &self.proxy_list_url {
            None => Some(DEFAULT_PROXY_LIST_URL.to_owned()),
            Some(url) if url.trim().is_empty() => None,
            Some(url) => Some(url.clone()),
        };
        let list_urls: Vec<String> = if self.tracker_list_urls.is_empty() {
            DEFAULT_TRACKER_LIST_URLS.map(str::to_owned).to_vec()
        } else {
            self.tracker_list_urls
                .iter()
                .filter(|u| !u.trim().is_empty())
                .cloned()
                .collect()
        };
        let cache = cli_cache_dir();
        let mut raw_trackers = extra_trackers;
        raw_trackers.extend(DEFAULT_BOOTSTRAP_TRACKERS.iter().map(|s| (*s).to_owned()));
        raw_trackers.extend(fetch_tracker_lists(&list_urls, cache.as_deref()));
        let all_trackers = global_trackers(raw_trackers.clone());
        Ok(PeerPolicy {
            proxy: ProxyPool::new(proxies, list_url, cache),
            upload_while_downloading: !self.no_upload_while_downloading,
            keep_sharing: true,
            upload_bps: self.upload_bps(),
            trackers: http_trackers(raw_trackers),
            all_trackers,
            extra_peers,
            stall_timeout: Duration::from_secs(120),
            proxy_recheck_interval: Duration::from_secs(15),
            share_root: default_share_root(),
        })
    }
}

/// Return a flag that is set on SIGINT or SIGTERM (Ctrl+C, Ctrl+Break or
/// console close on Windows), so sessions stop cleanly and temp and share
/// folders are removed. The handlers are registered before this returns, so
/// call it before creating anything that needs cleanup.
///
/// Public so a binary entry point (for example a CLI command that owns its
/// own cancellation flag) can install the same signal handling once, instead
/// of duplicating signal registration.
pub fn stop_signal_flag() -> Result<std::sync::Arc<AtomicBool>> {
    let flag = std::sync::Arc::new(AtomicBool::new(false));
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    #[cfg(unix)]
    let wait = {
        use tokio::signal::unix::{SignalKind, signal};
        let _guard = runtime.enter();
        let mut interrupt = signal(SignalKind::interrupt())?;
        let mut terminate = signal(SignalKind::terminate())?;
        async move {
            tokio::select! {
                _ = interrupt.recv() => {}
                _ = terminate.recv() => {}
            }
        }
    };
    #[cfg(windows)]
    let wait = {
        use tokio::signal::windows;
        let _guard = runtime.enter();
        let mut c = windows::ctrl_c()?;
        let mut brk = windows::ctrl_break()?;
        let mut close = windows::ctrl_close()?;
        async move {
            tokio::select! {
                _ = c.recv() => {}
                _ = brk.recv() => {}
                _ = close.recv() => {}
            }
        }
    };
    #[cfg(not(any(unix, windows)))]
    let wait = {
        let _guard = runtime.enter();
        async move {
            let _ = tokio::signal::ctrl_c().await;
        }
    };
    let set = flag.clone();
    std::thread::spawn(move || {
        runtime.block_on(wait);
        set.store(true, Ordering::Relaxed);
    });
    Ok(flag)
}

fn decode_cli_info(torrent_info: Option<&str>) -> Result<Option<Vec<u8>>> {
    torrent_info
        .map(|text| base64_decode(text).context("--torrent-info must be base64"))
        .transpose()
}

/// `torrent-download`: proxied by default, direct only with `--no-proxy`.
/// `torrent_info` is the authored base64 info dictionary, if any.
pub fn cli_download(
    magnet: &str,
    torrent_info: Option<&str>,
    destination: &Path,
    sha256: &str,
    peers: Vec<SocketAddr>,
    proxy: &CliProxyOptions,
    options: &crate::archive::Options,
) -> Result<()> {
    let cancelled = stop_signal_flag()?;
    cli_download_with_cancel(
        magnet,
        torrent_info,
        destination,
        sha256,
        peers,
        proxy,
        options,
        &cancelled,
    )
}

/// Caller-owned cancellation, including the explicitly unproxied CLI path.
#[allow(clippy::too_many_arguments)]
pub fn cli_download_with_cancel(
    magnet: &str,
    torrent_info: Option<&str>,
    destination: &Path,
    sha256: &str,
    peers: Vec<SocketAddr>,
    proxy: &CliProxyOptions,
    options: &crate::archive::Options,
    cancelled: &AtomicBool,
) -> Result<()> {
    let info = decode_cli_info(torrent_info)?;
    if proxy.no_proxy {
        let checked = match &info {
            Some(bytes) => Some(check_torrent_info(
                bytes,
                &sanitize_magnet(magnet, &[])?.info_hash,
            )?),
            None => None,
        };
        return fetch_direct(
            magnet,
            checked.as_ref(),
            destination,
            sha256,
            peers,
            cancelled,
            options,
        );
    }
    let policy = proxy.policy(Vec::new(), peers)?;
    fetch_authored(
        AuthoredTorrent {
            magnet,
            torrent_info: info.as_deref(),
        },
        destination,
        sha256,
        &policy,
        cancelled,
        options,
        |_| {},
    )?;
    Ok(())
}

/// `torrent-seed`. With `--authored-magnet` it shares under that identity and
/// never mints a torrent. Without it, it mints one for a maintainer to author.
/// Proxied by default; `--no-proxy` opens a listener. Every path serves a
/// private copy, never the user's file.
pub fn cli_seed(
    archive: &Path,
    trackers: Vec<String>,
    authored_magnet: Option<&str>,
    torrent_info: Option<&str>,
    plain: bool,
    proxy: &CliProxyOptions,
) -> Result<()> {
    let info = decode_cli_info(torrent_info)?;
    let until = proxy.share_until();
    match (authored_magnet, plain, proxy.no_proxy) {
        (None, true, true) => {
            ensure!(info.is_none(), "--torrent-info needs --authored-magnet");
            seed_plain(archive, trackers).map(|_| ())
        }
        (None, true, false) => {
            ensure!(info.is_none(), "--torrent-info needs --authored-magnet");
            seed_minted_proxied(archive, trackers, proxy)
        }
        (None, false, _) => {
            ensure!(info.is_none(), "--torrent-info needs --authored-magnet");
            let cancelled = stop_signal_flag()?;
            let entry = derive_encrypted_torrent_cancelled(
                archive,
                &[],
                &crate::archive::Options::default(),
                &cancelled,
            )?;
            cli_seed_derived_with_cancel(archive, &entry, trackers, proxy, &cancelled)
        }
        (Some(magnet), _, no_proxy) => {
            // Handlers first, so a signal during the copy still cleans up.
            let cancelled = stop_signal_flag()?;
            ensure!(archive.is_file(), "Seed archive does not exist");
            crate::archive::verify(
                archive,
                archive,
                &crate::archive::Options::default(),
                &AtomicBool::new(false),
            )?;
            let sha256 = file_sha256(archive)?;
            let policy;
            let share_root = default_share_root();
            let transport = if no_proxy {
                ShareTransport::Direct {
                    upload_bps: proxy.upload_bps(),
                    share_root: &share_root,
                    trackers: &trackers,
                    allow_i2p: false,
                }
            } else {
                policy = proxy.policy(trackers, Vec::new())?;
                if policy.is_direct() {
                    ShareTransport::Direct {
                        upload_bps: policy.capped_upload(),
                        share_root: &policy.share_root,
                        trackers: &policy.all_trackers,
                        allow_i2p: use_i2p_transport(&policy.extra_peers),
                    }
                } else {
                    ShareTransport::Proxied(&policy)
                }
            };
            let magnet_text = magnet.to_owned();
            let sha = sha256.clone();
            let outcome = share_authored(
                archive,
                AuthoredTorrent {
                    magnet,
                    torrent_info: info.as_deref(),
                },
                &sha256,
                transport,
                until,
                &cancelled,
                |peer| {
                    // Same line as legacy `torrent-seed`, printed once sharing starts.
                    if let Ok(line) = serde_json::to_string(&SeedInfo {
                        magnet: magnet_text.clone(),
                        sha256: sha.clone(),
                        peer: peer.map(|p| p.to_string()),
                        torrent_info: None,
                    }) {
                        println!("{line}");
                        let _ = std::io::stdout().flush();
                    }
                },
            )?;
            println!("{}", serde_json::to_string(&outcome)?);
            match outcome {
                ShareOutcome::Stopped { .. } => Ok(()),
                other => anyhow::bail!("Not shared: {}", serde_json::to_string(&other)?),
            }
        }
    }
}

pub fn cli_seed_derived(
    archive: &Path,
    entry: &crate::resource_index::CatalogEntry,
    trackers: Vec<String>,
    proxy: &CliProxyOptions,
) -> Result<()> {
    let cancelled = stop_signal_flag()?;
    cli_seed_derived_with_cancel(archive, entry, trackers, proxy, &cancelled)
}

pub fn cli_seed_derived_batch(
    items: &[(crate::resource_index::CatalogEntry, PathBuf)],
    trackers: Vec<String>,
    proxy: &CliProxyOptions,
) -> Result<()> {
    ensure!(!items.is_empty(), "No derived archives to seed");
    let mut seen_hashes = HashSet::new();
    let deduped: Vec<_> = items
        .iter()
        .filter(|(entry, _)| seen_hashes.insert(entry.info_hash.to_ascii_lowercase()))
        .collect();
    if deduped.len() == 1 {
        let (entry, path) = deduped[0];
        return cli_seed_derived(path, entry, trackers, proxy);
    }
    ensure!(
        proxy.no_proxy
            || proxy
                .policy(trackers.clone(), Vec::new())
                .is_ok_and(|p| p.is_direct()),
        "Multi-archive seeding requires --no-proxy or direct transport"
    );
    let cancelled = stop_signal_flag()?;
    let share_root = default_share_root();
    let policy_trackers = global_trackers(trackers);
    let upload_bps = proxy.upload_bps();
    let fd_pool = Arc::new(ReadOnlyFdPool::new(MAX_READ_ONLY_FDS));
    let session_root = tempfile::Builder::new()
        .prefix(".modsync-derive-seeder-")
        .tempdir()?;
    let mut prepared = Vec::with_capacity(deduped.len());
    for (entry, path) in deduped {
        let info_bytes = base64_decode(&entry.torrent_info)?;
        let checked = check_torrent_info(&info_bytes, &entry.info_hash)?;
        let cipher = Some(derive_p2p_cipher(&entry.sha256)?);
        prepared.push((entry.clone(), path.clone(), checked, cipher));
    }
    let runtime = tokio::runtime::Runtime::new()?;
    runtime.block_on(async {
        let session = direct_session_configured(
            session_root.path().to_path_buf(),
            0,
            upload_bps,
            Some(sharing_peer_options()),
            false,
            &policy_trackers,
            Some(prepared.len().clamp(1, 16)),
        )
        .await?;
        let peer = session
            .listen_addr()
            .map(|a| local_peer(a.port()).to_string());
        for (entry, path, checked, cipher) in prepared {
            let storage =
                ReadOnlyFileStorageFactory::new(path, checked.length, cipher, fd_pool.clone());
            let _ = session
                .add_torrent(
                    AddTorrent::from_bytes(checked.torrent),
                    Some(librqbit::AddTorrentOptions {
                        paused: false,
                        overwrite: true,
                        output_folder: Some(session_root.path().to_string_lossy().into_owned()),
                        trackers: (!policy_trackers.is_empty()).then(|| policy_trackers.clone()),
                        storage_factory: Some(librqbit::storage::StorageFactoryExt::boxed(storage)),
                        ..Default::default()
                    }),
                )
                .await?;
            println!(
                "{}",
                serde_json::to_string(&SeedInfo {
                    magnet: entry.magnet,
                    sha256: entry.sha256,
                    peer: peer.clone(),
                    torrent_info: Some(entry.torrent_info),
                })?
            );
            let _ = std::io::stdout().flush();
        }
        let _ = &share_root;
        wait_for_cancel(&cancelled).await;
        session.stop().await;
        Ok::<_, anyhow::Error>(())
    })
}

fn cli_seed_derived_with_cancel(
    archive: &Path,
    entry: &crate::resource_index::CatalogEntry,
    trackers: Vec<String>,
    proxy: &CliProxyOptions,
    cancelled: &AtomicBool,
) -> Result<()> {
    let info_bytes = base64_decode(&entry.torrent_info)?;
    let policy;
    let share_root = default_share_root();
    let transport = if proxy.no_proxy {
        ShareTransport::Direct {
            upload_bps: proxy.upload_bps(),
            share_root: &share_root,
            trackers: &trackers,
            allow_i2p: false,
        }
    } else {
        policy = proxy.policy(trackers, Vec::new())?;
        if policy.is_direct() {
            ShareTransport::Direct {
                upload_bps: policy.capped_upload(),
                share_root: &policy.share_root,
                trackers: &policy.all_trackers,
                allow_i2p: use_i2p_transport(&policy.extra_peers),
            }
        } else {
            ShareTransport::Proxied(&policy)
        }
    };
    let until = ShareUntil {
        max_duration: proxy
            .share_hours
            .filter(|&h| h > 0.0)
            .map(|h| Duration::from_secs_f64(h * 3600.0)),
        max_ratio: proxy.share_ratio.filter(|&r| r > 0.0),
    };
    let outcome = share_authored(
        archive,
        AuthoredTorrent {
            magnet: &entry.magnet,
            torrent_info: Some(&info_bytes),
        },
        &entry.sha256,
        transport,
        until,
        cancelled,
        |peer| {
            if let Ok(line) = serde_json::to_string(&SeedInfo {
                magnet: entry.magnet.clone(),
                sha256: entry.sha256.clone(),
                peer: peer.map(|p| p.to_string()),
                torrent_info: Some(entry.torrent_info.clone()),
            }) {
                println!("{line}");
                let _ = std::io::stdout().flush();
            }
        },
    )?;
    match outcome {
        ShareOutcome::Stopped { .. } => Ok(()),
        other => anyhow::bail!("Not shared: {}", serde_json::to_string(&other)?),
    }
}

fn seed_minted_proxied(
    archive: &Path,
    trackers: Vec<String>,
    proxy: &CliProxyOptions,
) -> Result<()> {
    ensure!(archive.is_file(), "Seed archive does not exist");
    crate::archive::verify(
        archive,
        archive,
        &crate::archive::Options::default(),
        &AtomicBool::new(false),
    )?;
    let sha256 = file_sha256(archive)?;
    let cancelled = stop_signal_flag()?;
    let policy = proxy.policy(trackers, Vec::new())?;
    let targets = HealthTarget::from_sources(&policy.trackers, &[]);
    if targets.is_empty() {
        return Err(PeerUnavailable::NoPeerSource.into());
    }
    let proxy = policy
        .proxy
        .next_healthy(&targets)
        .ok_or(PeerUnavailable::NoWorkingProxy)?;
    let name = archive
        .file_name()
        .and_then(|n| n.to_str())
        .context("Seed archive needs a UTF-8 file name")?;
    let copy = ShareCopy::create(archive, name, &policy.share_root, &sha256)?
        .context("Seed archive changed while it was copied")?;
    ensure!(!cancelled.load(Ordering::Relaxed), "Seeding cancelled");
    let runtime = tokio::runtime::Runtime::new()?;
    runtime.block_on(async {
        let session = proxied_session(
            copy.dir.path().to_path_buf(),
            proxy,
            &policy.trackers,
            policy.capped_upload(),
            false,
        )
        .await?;
        let (torrent, _) = session
            .create_and_serve_torrent(
                &copy.path,
                librqbit::CreateTorrentOptions {
                    trackers: policy.trackers.clone(),
                    piece_length: Some(PIECE_LENGTH),
                    ..Default::default()
                },
            )
            .await?;
        println!(
            "{}",
            serde_json::to_string(&SeedInfo {
                magnet: torrent.as_magnet().to_string(),
                sha256: sha256.clone(),
                peer: None,
                torrent_info: Some(base64_encode(torrent.as_info().info.raw_bytes.as_ref())),
            })?
        );
        wait_for_cancel(&cancelled).await;
        session.stop().await;
        Ok::<_, anyhow::Error>(())
    })
}

// ---------------------------------------------------------------------------
// Direct read-only storage, shared concurrent P2P session, and catalog seeding.
// ---------------------------------------------------------------------------

const MAX_READ_ONLY_FDS: usize = 128;

#[cfg(unix)]
type PooledFile = Arc<File>;
#[cfg(not(unix))]
type PooledFile = Arc<Mutex<File>>;

pub(crate) struct ReadOnlyFdPool {
    max_open: usize,
    entries: Mutex<VecDeque<(PathBuf, PooledFile)>>,
}

impl ReadOnlyFdPool {
    pub(crate) fn new(max_open: usize) -> Self {
        Self {
            max_open: max_open.max(8),
            entries: Mutex::new(VecDeque::new()),
        }
    }

    fn get_or_open(&self, path: &Path) -> Result<PooledFile> {
        {
            let mut entries = self.entries.lock().unwrap();
            if let Some(pos) = entries.iter().position(|(p, _)| p == path) {
                let item = entries.remove(pos).unwrap();
                let handle = item.1.clone();
                entries.push_back(item);
                return Ok(handle);
            }
        }
        let file = File::open(path)
            .with_context(|| format!("Could not open {} read-only", path.display()))?;
        #[cfg(unix)]
        let wrapped = Arc::new(file);
        #[cfg(not(unix))]
        let wrapped = Arc::new(Mutex::new(file));

        let mut entries = self.entries.lock().unwrap();
        if let Some(pos) = entries.iter().position(|(p, _)| p == path) {
            return Ok(entries[pos].1.clone());
        }
        if entries.len() >= self.max_open {
            entries.pop_front();
        }
        entries.push_back((path.to_path_buf(), wrapped.clone()));
        Ok(wrapped)
    }
}

#[derive(Clone)]
struct ReadOnlyFileStorageFactory {
    path: Arc<PathBuf>,
    expected_len: u64,
    cipher: Option<([u8; 32], [u8; 16])>,
    fd_pool: Arc<ReadOnlyFdPool>,
}

impl ReadOnlyFileStorageFactory {
    fn new(
        path: PathBuf,
        expected_len: u64,
        cipher: Option<([u8; 32], [u8; 16])>,
        fd_pool: Arc<ReadOnlyFdPool>,
    ) -> Self {
        Self {
            path: Arc::new(path),
            expected_len,
            cipher,
            fd_pool,
        }
    }
}

struct ReadOnlyFileStorage {
    path: Arc<PathBuf>,
    expected_len: u64,
    cipher: Option<([u8; 32], [u8; 16])>,
    fd_pool: Arc<ReadOnlyFdPool>,
    is_padding: Vec<bool>,
}

impl librqbit::storage::StorageFactory for ReadOnlyFileStorageFactory {
    type Storage = ReadOnlyFileStorage;

    fn create(
        &self,
        _shared: &librqbit::ManagedTorrentShared,
        metadata: &librqbit::TorrentMetadata,
    ) -> anyhow::Result<Self::Storage> {
        Ok(ReadOnlyFileStorage {
            path: self.path.clone(),
            expected_len: self.expected_len,
            cipher: self.cipher,
            fd_pool: self.fd_pool.clone(),
            is_padding: metadata
                .file_infos
                .iter()
                .map(|f| f.attrs.padding)
                .collect(),
        })
    }

    fn clone_box(&self) -> librqbit::storage::BoxStorageFactory {
        librqbit::storage::StorageFactoryExt::boxed(self.clone())
    }
}

impl librqbit::storage::TorrentStorage for ReadOnlyFileStorage {
    fn init(
        &mut self,
        _shared: &librqbit::ManagedTorrentShared,
        metadata: &librqbit::TorrentMetadata,
    ) -> anyhow::Result<()> {
        let non_padding: Vec<_> = metadata
            .file_infos
            .iter()
            .filter(|f| !f.attrs.padding)
            .collect();
        ensure!(
            non_padding.len() == 1,
            "ReadOnlyFileStorage supports single-file torrents only"
        );
        ensure!(
            non_padding[0].len == self.expected_len,
            "Torrent file length {} does not match expected {}",
            non_padding[0].len,
            self.expected_len
        );
        self.is_padding = metadata
            .file_infos
            .iter()
            .map(|f| f.attrs.padding)
            .collect();
        let meta = std::fs::symlink_metadata(self.path.as_ref())
            .with_context(|| format!("Missing seeded file {}", self.path.display()))?;
        ensure!(
            meta.file_type().is_file(),
            "Seeded path must be a regular file"
        );
        ensure!(
            meta.len() == self.expected_len,
            "Seeded file {} size {} does not match {}",
            self.path.display(),
            meta.len(),
            self.expected_len
        );
        Ok(())
    }

    fn pread_exact(&self, file_id: usize, offset: u64, buf: &mut [u8]) -> anyhow::Result<()> {
        if self.is_padding.get(file_id).copied().unwrap_or(false) {
            buf.fill(0);
            return Ok(());
        }
        ensure!(file_id == 0, "Unexpected file id {file_id}");
        let file = self.fd_pool.get_or_open(self.path.as_ref())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::FileExt;
            file.read_exact_at(buf, offset)
                .with_context(|| format!("pread failed for {}", self.path.display()))?;
        }
        #[cfg(not(unix))]
        {
            let mut guard = file
                .lock()
                .map_err(|_| anyhow::anyhow!("Read-only file lock poisoned"))?;
            guard.seek(SeekFrom::Start(offset))?;
            guard.read_exact(buf)?;
        }
        if let Some(cipher) = &self.cipher {
            apply_ctr_at_offset(cipher, offset, buf)?;
        }
        Ok(())
    }

    fn pwrite_all(&self, _file_id: usize, _offset: u64, _buf: &[u8]) -> anyhow::Result<()> {
        anyhow::bail!("Read-only torrent storage refuses writes")
    }

    fn remove_file(&self, _file_id: usize, _filename: &Path) -> anyhow::Result<()> {
        Ok(())
    }

    fn remove_directory_if_empty(&self, _path: &Path) -> anyhow::Result<()> {
        Ok(())
    }

    fn ensure_file_length(&self, file_id: usize, length: u64) -> anyhow::Result<()> {
        if self.is_padding.get(file_id).copied().unwrap_or(false) {
            return Ok(());
        }
        let meta = std::fs::metadata(self.path.as_ref())?;
        ensure!(
            meta.len() == length,
            "Read-only file {} length {} differs from {}",
            self.path.display(),
            meta.len(),
            length
        );
        Ok(())
    }

    fn take(&self) -> anyhow::Result<Box<dyn librqbit::storage::TorrentStorage>> {
        Ok(Box::new(Self {
            path: self.path.clone(),
            expected_len: self.expected_len,
            cipher: self.cipher,
            fd_pool: self.fd_pool.clone(),
            is_padding: self.is_padding.clone(),
        }))
    }
}

/// Shared swarm session for a download run: routes exclusively through the built-in
/// I2P overlay (or direct loopback when explicit peers are provided) while concurrently
/// uploading downloaded pieces and continuing to seed completed archives.
pub struct DirectPeerSession {
    root: tempfile::TempDir,
    runtime: tokio::runtime::Runtime,
    _i2p: Option<crate::overlay_transport::I2pLoopbackBridge>,
    i2p_trackers: Vec<String>,
    session: Arc<Session>,
    fd_pool: Arc<ReadOnlyFdPool>,
    enrolled: Mutex<HashSet<String>>,
    seed_root: tempfile::TempDir,
}

impl DirectPeerSession {
    pub fn new(policy: &PeerPolicy) -> Result<Self> {
        let root = tempfile::Builder::new()
            .prefix(".modsync-peer-dl-")
            .tempdir()?;
        let seed_root = tempfile::Builder::new()
            .prefix(".modsync-peer-seed-")
            .tempdir()?;
        let runtime = tokio::runtime::Runtime::new()?;
        let (i2p, i2p_trackers, session) = runtime.block_on(async {
            if use_i2p_transport(&policy.extra_peers) {
                let netdb_dir = policy.share_root.parent().map(|p| p.join("i2p-netdb"));
                let bridge = crate::overlay_transport::I2pLoopbackBridge::start(netdb_dir).await?;
                let trk = bridge.local_trackers().to_vec();
                let sess = i2p_session_configured(
                    root.path().to_path_buf(),
                    policy.capped_upload(),
                    Some(i2p_download_peer_options()),
                    !policy.upload_while_downloading,
                    Some(16),
                    &bridge,
                )
                .await?;
                Ok::<_, anyhow::Error>((Some(bridge), trk, sess))
            } else {
                let sess = direct_session_configured(
                    root.path().to_path_buf(),
                    0,
                    policy.capped_upload(),
                    Some(sharing_peer_options()),
                    !policy.upload_while_downloading,
                    &policy.all_trackers,
                    Some(16),
                )
                .await?;
                Ok((None, Vec::new(), sess))
            }
        })?;
        Ok(Self {
            root,
            runtime,
            _i2p: i2p,
            i2p_trackers,
            session,
            fd_pool: Arc::new(ReadOnlyFdPool::new(MAX_READ_ONLY_FDS)),
            enrolled: Mutex::new(HashSet::new()),
            seed_root,
        })
    }

    #[allow(clippy::too_many_arguments)]
    pub fn fetch_authored(
        &self,
        authored: AuthoredTorrent<'_>,
        destination: &Path,
        sha256: &str,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        options: &crate::archive::Options,
        mut on: impl FnMut(PeerProgress),
    ) -> Result<String> {
        let started = std::time::Instant::now();
        let mut bytes = 0u64;
        let result = self.fetch_authored_inner(
            authored,
            destination,
            sha256,
            policy,
            cancelled,
            options,
            |update| {
                if let PeerProgress::Transferring {
                    bytes: observed, ..
                } = &update
                {
                    bytes = bytes.max(*observed);
                }
                on(update);
            },
        );
        let error = result.as_ref().err().map(|error| format!("{error:#}"));
        crate::telemetry::global().record_download(
            &destination
                .file_name()
                .unwrap_or_default()
                .to_string_lossy(),
            result.is_ok(),
            started.elapsed(),
            bytes,
            Some("peer"),
            error.as_deref(),
        );
        result
    }

    #[allow(clippy::too_many_arguments)]
    fn fetch_authored_inner(
        &self,
        authored: AuthoredTorrent<'_>,
        destination: &Path,
        sha256: &str,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        options: &crate::archive::Options,
        mut on: impl FnMut(PeerProgress),
    ) -> Result<String> {
        ensure!(!destination.exists(), "Download destination already exists");
        ensure!(
            sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit()),
            "A 64-digit SHA-256 is required"
        );
        ensure!(!cancelled.load(Ordering::Relaxed), "Download cancelled");
        let magnet = sanitize_magnet(authored.magnet, &policy.all_trackers)?;
        let info = authored
            .torrent_info
            .map(|bytes| check_torrent_info(bytes, &magnet.info_hash))
            .transpose()?;
        let parent = destination
            .parent()
            .context("Choose a destination folder")?;
        let download_dir = self
            .root
            .path()
            .join(uuid::Uuid::new_v4().simple().to_string());
        std::fs::create_dir_all(&download_dir)?;
        let _cleanup = TempDirGuard(&download_dir);
        let download_folder = download_dir.to_string_lossy().into_owned();
        let reported_addr = self
            .session
            .listen_addr()
            .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));

        let session = &self.session;
        let trackers: Vec<String> = if !self.i2p_trackers.is_empty() {
            self.i2p_trackers.clone()
        } else {
            magnet.all_trackers.clone()
        };
        let extra_peers = &policy.extra_peers;
        let stall_timeout = policy.stall_timeout;

        let mut torrent_bytes: Option<Vec<u8>> =
            info.as_ref().map(|checked| checked.torrent.clone());
        self.runtime.block_on(async {
            let add_opts = || librqbit::AddTorrentOptions {
                overwrite: true,
                output_folder: Some(download_folder.clone()),
                trackers: (!trackers.is_empty()).then(|| trackers.clone()),
                initial_peers: (!extra_peers.is_empty()).then(|| extra_peers.clone()),
                ..Default::default()
            };
            let add_fut = async {
                let bytes = match &torrent_bytes {
                    Some(bytes) => bytes.clone(),
                    None => {
                        let checked = resolve_checked_info(
                            session,
                            AddTorrent::from_url(authored.magnet),
                            add_opts(),
                            &magnet.info_hash,
                            parent,
                        )
                        .await?;
                        checked.torrent
                    }
                };
                torrent_bytes = Some(bytes.clone());
                session
                    .add_torrent(AddTorrent::from_bytes(bytes), Some(add_opts()))
                    .await
            };
            let mut handle = tokio::select! {
                added = add_fut => added?.into_handle().context("Torrent did not start")?,
                _ = wait_for_cancel(cancelled) => anyhow::bail!("Download cancelled"),
                _ = tokio::time::sleep(stall_timeout) => {
                    return Err(PeerUnavailable::Stalled.into());
                }
            };

            type ProgressSnapshot = (u64, Option<u64>, Option<u32>);
            let mut last_activity = u64::MAX;
            let mut last_change = std::time::Instant::now();
            let mut stall_retries = 0u8;
            let mut last_reported: Option<(ProgressSnapshot, std::time::Instant)> = None;
            let transfer_res: Result<()> = loop {
                let stats = handle.stats();
                if let Some(error) = &stats.error {
                    break Err(anyhow::anyhow!("Torrent failed: {error}"));
                }
                let total = (stats.total_bytes > 0).then_some(stats.total_bytes);
                let peers = stats.live.as_ref().map(|l| l.snapshot.peer_stats.live);
                let snapshot = (stats.progress_bytes, total, peers);
                let should_emit = match &last_reported {
                    Some((prev, prev_at)) => {
                        *prev != snapshot || prev_at.elapsed() >= Duration::from_secs(5)
                    }
                    None => true,
                };
                if should_emit {
                    on(PeerProgress::Transferring {
                        bytes: stats.progress_bytes,
                        total,
                        peers,
                        proxy: reported_addr,
                    });
                    last_reported = Some((snapshot, std::time::Instant::now()));
                }
                if stats.finished {
                    break Ok(());
                }
                let fetched = stats
                    .live
                    .as_ref()
                    .map_or(0, |live| live.snapshot.fetched_bytes);
                let activity = stats.progress_bytes.max(fetched);
                if activity != last_activity {
                    last_activity = activity;
                    last_change = std::time::Instant::now();
                } else if activity > 0
                    && stall_retries < 4
                    && last_change.elapsed() >= Duration::from_secs(120)
                {
                    let _ = session.delete(handle.id().into(), false).await;
                    tokio::time::sleep(Duration::from_secs(2)).await;
                    let retry_add = match &torrent_bytes {
                        Some(bytes) => AddTorrent::from_bytes(bytes.clone()),
                        None => AddTorrent::from_url(authored.magnet),
                    };
                    handle = tokio::select! {
                        added = session.add_torrent(retry_add, Some(add_opts())) => {
                            added?.into_handle().context("Torrent did not start")?
                        }
                        _ = wait_for_cancel(cancelled) => {
                            break Err(anyhow::anyhow!("Download cancelled"));
                        }
                        _ = tokio::time::sleep(stall_timeout) => {
                            break Err(PeerUnavailable::Stalled.into());
                        }
                    };
                    stall_retries += 1;
                    last_change = std::time::Instant::now();
                    continue;
                } else if last_change.elapsed() >= stall_timeout {
                    break Err(PeerUnavailable::Stalled.into());
                }
                tokio::select! {
                    _ = tokio::time::sleep(pause()) => {}
                    _ = wait_for_cancel(cancelled) => break Err(anyhow::anyhow!("Download cancelled")),
                }
            };
            // Remove staging handle without deleting staging files (until published/cleaned).
            let _ = session.delete(handle.id().into(), false).await;
            transfer_res
        })?;

        on(PeerProgress::Verifying);
        let file = only_file(&download_dir)?;
        let torrent_name = info
            .as_ref()
            .map(|i| i.name.as_str())
            .or_else(|| file.file_name().and_then(|n| n.to_str()));
        let cipher = resolve_stream_cipher(&magnet.info_hash, sha256, torrent_name)?;
        publish_with_cipher(&file, destination, sha256, cipher, cancelled, options)?;
        if policy.upload_while_downloading || policy.keep_sharing {
            self.enroll_seed(destination, authored, sha256, &magnet.all_trackers);
        }
        Ok(sha256.to_ascii_lowercase())
    }

    pub fn enroll_seed(
        &self,
        path: &Path,
        authored: AuthoredTorrent<'_>,
        sha256: &str,
        extra_trackers: &[String],
    ) {
        if !path.is_file() {
            return;
        }
        let Ok(magnet) = sanitize_magnet(authored.magnet, extra_trackers) else {
            return;
        };
        let key = magnet.info_hash.clone();
        {
            let mut enrolled = self.enrolled.lock().unwrap();
            if !enrolled.insert(key) {
                return;
            }
        }
        let path_owned = path.to_path_buf();
        let sha_owned = sha256.to_ascii_lowercase();
        let info_owned = authored.torrent_info.map(|b| b.to_vec());
        let session = self.session.clone();
        let fd_pool = self.fd_pool.clone();
        let seed_root = self.seed_root.path().to_string_lossy().into_owned();
        let trackers = if !self.i2p_trackers.is_empty() {
            self.i2p_trackers.clone()
        } else {
            magnet.all_trackers
        };

        self.runtime.spawn(async move {
            let checked = match info_owned {
                Some(bytes) => match check_torrent_info(&bytes, &magnet.info_hash) {
                    Ok(info) => info,
                    Err(_) => return,
                },
                None => {
                    let p = path_owned.clone();
                    let sha_for_rebuild = sha_owned.clone();
                    let mag_name = magnet.name.clone();
                    let expected_ih = magnet.info_hash.clone();
                    let flag = AtomicBool::new(false);
                    let rebuilt = match tokio::task::spawn_blocking(move || -> Result<Vec<u8>> {
                        let expected_opaque = opaque_torrent_name(&sha_for_rebuild)?;
                        if mag_name
                            .as_deref()
                            .is_some_and(|n| n.eq_ignore_ascii_case(&expected_opaque))
                        {
                            return rebuild_encrypted_single_info(&p, &sha_for_rebuild, &flag);
                        }
                        if mag_name.is_none() {
                            let encrypted =
                                rebuild_encrypted_single_info(&p, &sha_for_rebuild, &flag)?;
                            if format!("{:x}", sha1::Sha1::digest(&encrypted))
                                .eq_ignore_ascii_case(&expected_ih)
                            {
                                return Ok(encrypted);
                            }
                        }
                        let name = mag_name
                            .or_else(|| p.file_name()?.to_str().map(str::to_owned))
                            .context("Missing archive name")?;
                        rebuild_single_info(&p, &name, &flag)
                    })
                    .await
                    {
                        Ok(Ok(bytes)) => bytes,
                        _ => return,
                    };
                    match check_torrent_info(&rebuilt, &magnet.info_hash) {
                        Ok(info) => info,
                        Err(_) => return,
                    }
                }
            };
            let cipher = resolve_stream_cipher(&magnet.info_hash, &sha_owned, Some(&checked.name))
                .ok()
                .flatten();
            let Ok(meta) = std::fs::symlink_metadata(&path_owned) else {
                return;
            };
            if !meta.file_type().is_file() || meta.len() != checked.length {
                return;
            }
            let storage =
                ReadOnlyFileStorageFactory::new(path_owned, checked.length, cipher, fd_pool);
            let _ = session
                .add_torrent(
                    AddTorrent::from_bytes(checked.torrent),
                    Some(librqbit::AddTorrentOptions {
                        paused: false,
                        overwrite: true,
                        output_folder: Some(seed_root),
                        trackers: (!trackers.is_empty()).then_some(trackers),
                        storage_factory: Some(librqbit::storage::StorageFactoryExt::boxed(storage)),
                        ..Default::default()
                    }),
                )
                .await;
        });
    }
}

impl Drop for DirectPeerSession {
    fn drop(&mut self) {
        self.runtime.block_on(self.session.stop());
    }
}

struct TempDirGuard<'a>(&'a Path);

impl Drop for TempDirGuard<'_> {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(self.0);
    }
}

/// Seed every catalog archive present in `objects_dir` read-only over direct BitTorrent
/// until SIGINT/SIGTERM. Smallest archives are added first so they go live immediately.
pub fn cli_seed_catalog(
    objects_dir: &Path,
    catalog_path: Option<&Path>,
    listen_port: u16,
    upload_kibps: u32,
    concurrent_init: usize,
    extra_trackers: Vec<String>,
) -> Result<()> {
    ensure!(
        objects_dir.is_dir(),
        "Objects directory does not exist: {}",
        objects_dir.display()
    );
    let cancelled = stop_signal_flag()?;
    let external_catalog = catalog_path
        .map(crate::resource_index::load_catalog_file)
        .transpose()?;
    let entries: &[crate::resource_index::CatalogEntry] = match &external_catalog {
        Some(cat) => &cat.entries,
        None => crate::resource_index::entries(),
    };

    let mut items = Vec::new();
    let mut seen_info_hashes = HashSet::new();
    for entry in entries {
        let info_hash_lower = entry.info_hash.to_ascii_lowercase();
        if !seen_info_hashes.insert(info_hash_lower.clone()) {
            continue;
        }
        let obj_path = objects_dir.join(entry.sha256.to_ascii_lowercase());
        let Ok(meta) = std::fs::symlink_metadata(&obj_path) else {
            continue;
        };
        if !meta.file_type().is_file() || meta.len() != entry.bytes {
            continue;
        }
        let info_bytes = match base64_decode(&entry.torrent_info) {
            Ok(bytes) => bytes,
            Err(error) => {
                eprintln!(
                    "Skipping {} ({}): invalid torrent_info ({error:#})",
                    entry.name, entry.sha256
                );
                continue;
            }
        };
        let checked = match check_torrent_info(&info_bytes, &info_hash_lower) {
            Ok(checked) => checked,
            Err(error) => {
                eprintln!("Skipping {} ({}): {error:#}", entry.name, entry.sha256);
                continue;
            }
        };
        let cipher = if entry.encrypted {
            match opaque_torrent_name(&entry.sha256).and_then(|expected_opaque| {
                ensure!(
                    checked.name == expected_opaque,
                    "Encrypted entry torrent_info name {} does not match expected opaque name {}",
                    checked.name,
                    expected_opaque
                );
                derive_p2p_cipher(&entry.sha256)
            }) {
                Ok(c) => Some(c),
                Err(error) => {
                    eprintln!("Skipping {} ({}): {error:#}", entry.name, entry.sha256);
                    continue;
                }
            }
        } else {
            None
        };
        items.push((entry.bytes, entry.name.clone(), obj_path, checked, cipher));
    }
    ensure!(
        !items.is_empty(),
        "No catalog objects matched in {}",
        objects_dir.display()
    );
    // Smallest archives verify and start seeding within seconds.
    items.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));

    let use_i2p = use_i2p_transport(&[]);
    let cache = cli_cache_dir();
    let netdb_dir = cache
        .as_deref()
        .and_then(|d| d.parent().map(|p| p.join("i2p-netdb")));
    let clearnet_trackers = if !use_i2p {
        let list_urls: Vec<String> = DEFAULT_TRACKER_LIST_URLS.map(str::to_owned).to_vec();
        let mut raw_trackers = extra_trackers;
        raw_trackers.extend(DEFAULT_BOOTSTRAP_TRACKERS.iter().map(|s| (*s).to_owned()));
        raw_trackers.extend(fetch_tracker_lists(&list_urls, cache.as_deref()));
        global_trackers(raw_trackers)
    } else {
        Vec::new()
    };

    let upload_bps = if upload_kibps == 0 {
        None
    } else {
        NonZeroU32::new(upload_kibps.saturating_mul(1024).max(MIN_UPLOAD_BPS))
    };

    let session_root = tempfile::Builder::new()
        .prefix(".modsync-catalog-seeder-")
        .tempdir()?;
    let fd_pool = Arc::new(ReadOnlyFdPool::new(MAX_READ_ONLY_FDS));
    let total = items.len();
    let runtime = tokio::runtime::Runtime::new()?;
    runtime.block_on(async {
        let (_i2p_guard, session, all_trackers) = if use_i2p {
            let bridge = crate::overlay_transport::I2pLoopbackBridge::start(netdb_dir).await?;
            let trk = bridge.local_trackers().to_vec();
            let sess = i2p_session_configured(
                session_root.path().to_path_buf(),
                upload_bps,
                Some(sharing_peer_options()),
                false,
                Some(concurrent_init.clamp(1, 32)),
                &bridge,
            )
            .await?;
            (Some(bridge), sess, trk)
        } else {
            let sess = direct_session_configured(
                session_root.path().to_path_buf(),
                listen_port,
                upload_bps,
                Some(sharing_peer_options()),
                false,
                &clearnet_trackers,
                Some(concurrent_init.clamp(1, 32)),
            )
            .await?;
            (None, sess, clearnet_trackers)
        };
        eprintln!(
            "modsync catalog seeder ready ({total} matching archives, i2p={use_i2p}, {} trackers)",
            all_trackers.len()
        );
        let mut handles = Vec::with_capacity(total);
        for (bytes, name, obj_path, checked, cipher) in items {
            if cancelled.load(Ordering::Relaxed) {
                break;
            }
            let storage =
                ReadOnlyFileStorageFactory::new(obj_path, bytes, cipher, fd_pool.clone());
            match session
                .add_torrent(
                    AddTorrent::from_bytes(checked.torrent),
                    Some(librqbit::AddTorrentOptions {
                        paused: false,
                        overwrite: true,
                        output_folder: Some(session_root.path().to_string_lossy().into_owned()),
                        trackers: (!all_trackers.is_empty()).then(|| all_trackers.clone()),
                        storage_factory: Some(librqbit::storage::StorageFactoryExt::boxed(storage)),
                        ..Default::default()
                    }),
                )
                .await
            {
                Ok(resp) => {
                    if let Some(handle) = resp.into_handle() {
                        handles.push(handle);
                    }
                }
                Err(error) => {
                    eprintln!("Warning: could not add {name} to seeder session: {error:#}");
                }
            }
        }
        while !cancelled.load(Ordering::Relaxed) {
            let mut seeding = 0usize;
            let mut initializing = 0usize;
            let mut errored = 0usize;
            let mut uploaded = 0u64;
            let mut peers = 0u32;
            for handle in &handles {
                let stats = handle.stats();
                uploaded = uploaded.saturating_add(stats.uploaded_bytes);
                if let Some(live) = &stats.live {
                    peers = peers.saturating_add(live.snapshot.peer_stats.live);
                }
                if stats.error.is_some() {
                    errored += 1;
                } else if matches!(stats.state, librqbit::TorrentStatsState::Initializing { .. }) {
                    initializing += 1;
                } else if stats.finished {
                    seeding += 1;
                }
            }
            eprintln!(
                "catalog_status total={total} seeding={seeding} initializing={initializing} errored={errored} live_peers={peers} uploaded_bytes={uploaded}"
            );
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(10)) => {}
                _ = wait_for_cancel(&cancelled) => break,
            }
        }
        session.stop().await;
        Ok::<_, anyhow::Error>(())
    })
}

// ---------------------------------------------------------------------------
// Adaptive 4-Tier Firewall-Safe P2P Cascade, Connected-UDP BEP-15 Helper,
// Persisted Transport Health (`transport-health.json`), and Concurrent SeedEngine.
// ---------------------------------------------------------------------------

fn clearnet_peer_options() -> librqbit::PeerConnectionOptions {
    librqbit::PeerConnectionOptions {
        connect_timeout: Some(Duration::from_secs(10)),
        read_write_timeout: Some(Duration::from_secs(60)),
        keep_alive_interval: Some(Duration::from_secs(30)),
    }
}

/// Outbound-only clearnet BitTorrent session: `listen: None`, `dht: None`, and
/// `disable_local_service_discovery: true` disable inbound peer listeners.
/// librqbit 9.0.1 still binds its UDP tracker socket unconditionally.
async fn outbound_clearnet_session(
    root: PathBuf,
    http_trackers: &[String],
    upload_bps: Option<NonZeroU32>,
    disable_upload: bool,
    concurrent_init_limit: Option<usize>,
) -> Result<Arc<Session>> {
    let trackers: HashSet<reqwest::Url> = http_trackers
        .iter()
        .filter_map(|t| reqwest::Url::parse(t).ok())
        .filter(|u| matches!(u.scheme(), "http" | "https"))
        .collect();
    Session::new_with_opts(
        root,
        librqbit::SessionOptions {
            disable_upload,
            dht: None,
            listen: None,
            disable_local_service_discovery: true,
            connect: Some(librqbit::ConnectionOptions {
                proxy_url: None,
                enable_tcp: true,
                peer_opts: Some(clearnet_peer_options()),
            }),
            concurrent_init_limit,
            ipv4_only: true,
            persistence: None,
            fastresume: false,
            blocklist_url: None,
            allowlist_url: None,
            trackers,
            ratelimits: librqbit::limits::LimitsConfig {
                upload_bps,
                download_bps: None,
            },
            ..Default::default()
        },
    )
    .await
}

fn decode_hex_20(hex_str: &str) -> Option<[u8; 20]> {
    let trimmed = hex_str.trim();
    if trimmed.len() != 40 || !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let mut out = [0u8; 20];
    for (i, byte) in out.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&trimmed[i * 2..i * 2 + 2], 16).ok()?;
    }
    Some(out)
}

async fn query_single_udp_tracker_connected(
    tracker_url: String,
    info_hash: [u8; 20],
    left_bytes: u64,
    allow_loopback: bool,
) -> Option<Vec<SocketAddr>> {
    let parsed = reqwest::Url::parse(&tracker_url).ok()?;
    if parsed.scheme() != "udp" {
        return None;
    }
    let host = parsed.host_str()?.trim_matches(['[', ']']).to_owned();
    let port = parsed.port().unwrap_or(80);
    let resolved = tokio::time::timeout(
        Duration::from_secs(2),
        tokio::net::lookup_host((host.as_str(), port)),
    )
    .await
    .ok()?
    .ok()?;
    let remote = resolved.into_iter().find(|addr| {
        addr.is_ipv4() && (is_global_ip(addr.ip()) || (allow_loopback && addr.ip().is_loopback()))
    })?;

    let sock = tokio::net::UdpSocket::bind((Ipv4Addr::UNSPECIFIED, 0))
        .await
        .ok()?;
    // Connect the socket to the exact tracker endpoint so the OS stateful firewall
    // treats it strictly as a 5-tuple outbound client flow (like DNS) and drops all
    // unsolicited datagrams from any other IP:port.
    sock.connect(remote).await.ok()?;

    let (tx1, tx2, key_rand, peer_suffix): (u32, u32, u32, [u8; 12]) = {
        use rand::RngExt;
        let mut rng = rand::rng();
        let mut suffix = [0u8; 12];
        rng.fill(&mut suffix);
        (rng.random(), rng.random(), rng.random(), suffix)
    };

    // BEP-15 Connect request (16 bytes).
    let mut connect_req = [0u8; 16];
    connect_req[0..8].copy_from_slice(&0x0417_2710_1980u64.to_be_bytes());
    connect_req[8..12].copy_from_slice(&0u32.to_be_bytes());
    connect_req[12..16].copy_from_slice(&tx1.to_be_bytes());
    sock.send(&connect_req).await.ok()?;

    let mut connect_resp = [0u8; 64];
    let n = tokio::time::timeout(Duration::from_millis(1500), sock.recv(&mut connect_resp))
        .await
        .ok()?
        .ok()?;
    if n < 16 {
        return None;
    }
    let action = u32::from_be_bytes(connect_resp[0..4].try_into().ok()?);
    let rx_tx1 = u32::from_be_bytes(connect_resp[4..8].try_into().ok()?);
    if action != 0 || rx_tx1 != tx1 {
        return None;
    }
    let connection_id = u64::from_be_bytes(connect_resp[8..16].try_into().ok()?);

    // BEP-15 Announce request (98 bytes).
    let mut peer_id = [0u8; 20];
    peer_id[0..8].copy_from_slice(b"-MS0001-");
    peer_id[8..20].copy_from_slice(&peer_suffix);

    let mut announce_req = [0u8; 98];
    announce_req[0..8].copy_from_slice(&connection_id.to_be_bytes());
    announce_req[8..12].copy_from_slice(&1u32.to_be_bytes());
    announce_req[12..16].copy_from_slice(&tx2.to_be_bytes());
    announce_req[16..36].copy_from_slice(&info_hash);
    announce_req[36..56].copy_from_slice(&peer_id);
    announce_req[56..64].copy_from_slice(&0u64.to_be_bytes()); // downloaded
    announce_req[64..72].copy_from_slice(&left_bytes.to_be_bytes()); // left
    announce_req[72..80].copy_from_slice(&0u64.to_be_bytes()); // uploaded
    announce_req[80..84].copy_from_slice(&0u32.to_be_bytes()); // event = none
    announce_req[84..88].copy_from_slice(&0u32.to_be_bytes()); // ip = default
    announce_req[88..92].copy_from_slice(&key_rand.to_be_bytes());
    announce_req[92..96].copy_from_slice(&50i32.to_be_bytes()); // num_want
    announce_req[96..98].copy_from_slice(&0u16.to_be_bytes()); // outbound-only (no listen port)
    sock.send(&announce_req).await.ok()?;

    let mut announce_resp = [0u8; 2048];
    let n2 = tokio::time::timeout(Duration::from_millis(1500), sock.recv(&mut announce_resp))
        .await
        .ok()?
        .ok()?;
    if n2 < 20 {
        return None;
    }
    let action2 = u32::from_be_bytes(announce_resp[0..4].try_into().ok()?);
    let rx_tx2 = u32::from_be_bytes(announce_resp[4..8].try_into().ok()?);
    if action2 != 1 || rx_tx2 != tx2 {
        return None;
    }
    let mut peers = Vec::new();
    for chunk in announce_resp[20..n2].chunks_exact(6) {
        let ip = Ipv4Addr::new(chunk[0], chunk[1], chunk[2], chunk[3]);
        let p = u16::from_be_bytes([chunk[4], chunk[5]]);
        if p > 0 && (is_global_ip(IpAddr::V4(ip)) || (allow_loopback && ip.is_loopback())) {
            peers.push(SocketAddr::from((ip, p)));
        }
    }
    Some(peers)
}

/// Discover peers from `udp://` trackers using connected ephemeral UDP sockets (BEP-15)
/// so `librqbit` never needs to run DHT or open an unconnected UDP server socket.
async fn announce_udp_trackers_connected(
    all_trackers: &[String],
    info_hash_hex: &str,
    left_bytes: u64,
) -> Vec<SocketAddr> {
    let Some(info_hash) = decode_hex_20(info_hash_hex) else {
        return Vec::new();
    };
    let allow_loopback = allow_loopback_p2p();
    let udp_urls: Vec<String> = all_trackers
        .iter()
        .filter(|t| t.trim().to_ascii_lowercase().starts_with("udp://"))
        .take(8)
        .cloned()
        .collect();
    if udp_urls.is_empty() {
        return Vec::new();
    }
    let tasks = udp_urls
        .into_iter()
        .map(|url| query_single_udp_tracker_connected(url, info_hash, left_bytes, allow_loopback));
    let results = futures::future::join_all(tasks).await;
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for list in results.into_iter().flatten() {
        for addr in list {
            if seen.insert(addr) {
                out.push(addr);
            }
        }
    }
    out
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TransportTier {
    ClearnetOutbound,
    I2p,
    Socks5,
}

impl TransportTier {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::ClearnetOutbound => "clearnet_outbound",
            Self::I2p => "i2p",
            Self::Socks5 => "socks5",
        }
    }

    fn from_token(token: &str) -> Option<Self> {
        match token.trim().to_ascii_lowercase().as_str() {
            "clearnet_outbound" | "clearnet" => Some(Self::ClearnetOutbound),
            "i2p" => Some(Self::I2p),
            "socks5" | "proxy" => Some(Self::Socks5),
            _ => None,
        }
    }

    fn base_cooldown_secs(self) -> u64 {
        match self {
            Self::ClearnetOutbound => 60,
            Self::I2p => 120,
            Self::Socks5 => 180,
        }
    }

    fn untried_score(self) -> f64 {
        match self {
            // Cold-start encrypted torrents try zero-bootstrap clearnet_outbound first (12s window)
            // for 80-200 MB/s k3s seeder throughput, failing over immediately to I2P -> SOCKS5.
            Self::ClearnetOutbound => 35.0,
            Self::I2p => 25.0,
            Self::Socks5 => 15.0,
        }
    }
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TierHealth {
    #[serde(default = "default_tier_state")]
    pub state: String,
    #[serde(default)]
    pub successes: u64,
    #[serde(default)]
    pub failures: u64,
    #[serde(default)]
    pub consecutive_failures: u32,
    #[serde(default)]
    pub cooldown_until: u64,
    #[serde(default)]
    pub ewma_throughput_bps: f64,
    #[serde(default)]
    pub ewma_connect_ms: f64,
}

fn default_tier_state() -> String {
    "unknown".to_owned()
}

impl Default for TierHealth {
    fn default() -> Self {
        Self {
            state: default_tier_state(),
            successes: 0,
            failures: 0,
            consecutive_failures: 0,
            cooldown_until: 0,
            ewma_throughput_bps: 0.0,
            ewma_connect_ms: 0.0,
        }
    }
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TransportHealthFile {
    pub schema: u32,
    pub tiers: BTreeMap<String, TierHealth>,
    #[serde(default)]
    pub last_good_proxies: Vec<String>,
}

impl Default for TransportHealthFile {
    fn default() -> Self {
        let mut tiers = BTreeMap::new();
        for tier in [
            TransportTier::ClearnetOutbound,
            TransportTier::I2p,
            TransportTier::Socks5,
        ] {
            tiers.insert(tier.as_str().to_owned(), TierHealth::default());
        }
        Self {
            schema: 1,
            tiers,
            last_good_proxies: Vec::new(),
        }
    }
}

fn epoch_secs_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn env_timeout_secs(name: &str, default_secs: u64) -> Duration {
    let secs = std::env::var(name)
        .ok()
        .and_then(|v| v.trim().parse::<u64>().ok())
        .unwrap_or(default_secs)
        .clamp(1, 300);
    Duration::from_secs(secs)
}

pub struct TransportHealthStore {
    path: Option<PathBuf>,
    data: Mutex<TransportHealthFile>,
}

impl TransportHealthStore {
    pub fn open(cache_dir: Option<&Path>) -> Self {
        let path = cache_dir.map(|d| d.join("transport-health.json"));
        let loaded = path
            .as_deref()
            .and_then(|p| std::fs::read(p).ok())
            .and_then(|bytes| serde_json::from_slice::<TransportHealthFile>(&bytes).ok())
            .filter(|f| f.schema == 1)
            .unwrap_or_default();
        Self {
            path,
            data: Mutex::new(loaded),
        }
    }

    fn persist_locked(&self, file: &TransportHealthFile) {
        let Some(path) = &self.path else {
            return;
        };
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        if let Ok(bytes) = serde_json::to_vec_pretty(file) {
            let _ = crate::recovery::atomic_write(path, &bytes);
        }
    }

    fn score(tier: TransportTier, health: &TierHealth) -> f64 {
        let total = health.successes.saturating_add(health.failures);
        if total == 0 {
            return tier.untried_score();
        }
        let success_rate = health.successes as f64 / total as f64;
        let mbps = (health.ewma_throughput_bps / (1024.0 * 1024.0)).max(0.0);
        let throughput_bonus = mbps.ln_1p() * 25.0;
        let latency_penalty = (health.ewma_connect_ms / 1000.0).clamp(0.0, 20.0);
        40.0 + success_rate * 80.0 + throughput_bonus - latency_penalty + tier.untried_score() * 0.1
    }

    pub fn plan_tiers(&self, is_encrypted: bool) -> Vec<TransportTier> {
        let explicit_override = std::env::var("MODSYNC_P2P_TRANSPORT").ok().and_then(|raw| {
            let trimmed = raw.trim();
            if trimmed.is_empty()
                || trimmed.eq_ignore_ascii_case("auto")
                || trimmed.eq_ignore_ascii_case("cascade")
            {
                return None;
            }
            let parsed: Vec<TransportTier> = trimmed
                .split(',')
                .filter_map(TransportTier::from_token)
                .collect();
            (!parsed.is_empty()).then_some(parsed)
        });
        let preserve_explicit_order = explicit_override.is_some();
        let candidates = explicit_override.unwrap_or_else(|| {
            vec![
                TransportTier::ClearnetOutbound,
                TransportTier::I2p,
                TransportTier::Socks5,
            ]
        });
        let eligible: Vec<TransportTier> = candidates
            .into_iter()
            .filter(|tier| match tier {
                TransportTier::I2p => true,
                TransportTier::Socks5 | TransportTier::ClearnetOutbound => is_encrypted,
            })
            .collect();
        if eligible.is_empty() {
            return Vec::new();
        }

        let now = epoch_secs_now();
        let guard = self.data.lock().unwrap();
        let mut active = Vec::new();
        let mut cooling = Vec::new();
        for tier in eligible {
            let health = guard.tiers.get(tier.as_str()).cloned().unwrap_or_default();
            if health.cooldown_until <= now {
                active.push((tier, Self::score(tier, &health)));
            } else {
                cooling.push((tier, health.cooldown_until));
            }
        }
        if !active.is_empty() {
            if !preserve_explicit_order {
                active.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));
            }
            return active.into_iter().map(|(t, _)| t).collect();
        }
        // Half-open probe: when all eligible tiers are in cooldown, probe only
        // the earliest-expiring tier before falling back to Origin.
        cooling.sort_by_key(|(_, until)| *until);
        cooling.into_iter().take(1).map(|(t, _)| t).collect()
    }

    pub fn last_good_proxies(&self) -> Vec<SocketAddr> {
        let guard = self.data.lock().unwrap();
        guard
            .last_good_proxies
            .iter()
            .filter_map(|s| parse_proxy_line(s))
            .collect()
    }

    pub fn record_success(
        &self,
        tier: TransportTier,
        bytes: u64,
        elapsed: Duration,
        connect_ms: f64,
        good_proxy: Option<SocketAddr>,
    ) {
        let mut guard = self.data.lock().unwrap();
        let entry = guard.tiers.entry(tier.as_str().to_owned()).or_default();
        entry.successes = entry.successes.saturating_add(1);
        entry.consecutive_failures = 0;
        entry.cooldown_until = 0;
        entry.state = "healthy".to_owned();
        let bps = bytes as f64 / elapsed.as_secs_f64().max(0.001);
        entry.ewma_throughput_bps = if entry.ewma_throughput_bps <= 0.0 {
            bps
        } else {
            0.35 * bps + 0.65 * entry.ewma_throughput_bps
        };
        entry.ewma_connect_ms = if entry.ewma_connect_ms <= 0.0 {
            connect_ms
        } else {
            0.35 * connect_ms + 0.65 * entry.ewma_connect_ms
        };
        if let Some(proxy) = good_proxy {
            let formatted = format!("socks5://{proxy}");
            guard.last_good_proxies.retain(|p| p != &formatted);
            guard.last_good_proxies.insert(0, formatted);
            guard.last_good_proxies.truncate(8);
        }
        self.persist_locked(&guard);
    }

    pub fn record_failure(&self, tier: TransportTier) {
        let now = epoch_secs_now();
        let mut guard = self.data.lock().unwrap();
        let entry = guard.tiers.entry(tier.as_str().to_owned()).or_default();
        entry.failures = entry.failures.saturating_add(1);
        entry.consecutive_failures = entry.consecutive_failures.saturating_add(1);
        let shift = entry.consecutive_failures.saturating_sub(1).min(6);
        let cooldown = (tier.base_cooldown_secs() << shift).min(3600);
        entry.cooldown_until = now.saturating_add(cooldown);
        entry.state = "cooldown".to_owned();
        self.persist_locked(&guard);
    }
}

struct ActiveI2pTier {
    _bridge: crate::overlay_transport::I2pLoopbackBridge,
    trackers: Vec<String>,
    session: Arc<Session>,
}

/// Adaptive 3-tier P2P session (`clearnet_outbound` <-> `i2p` <-> `socks5`)
/// ordered dynamically by `TransportHealthStore` before falling back to Tier 4 (`Origin`).
pub struct CascadePeerSession {
    root: tempfile::TempDir,
    seed_root: tempfile::TempDir,
    runtime: tokio::runtime::Runtime,
    fd_pool: Arc<ReadOnlyFdPool>,
    health: TransportHealthStore,
    cache_dir: Option<PathBuf>,
    i2p: AsyncMutex<Option<ActiveI2pTier>>,
    clearnet: AsyncMutex<Option<Arc<Session>>>,
    enrolled: Mutex<HashSet<String>>,
}

use tokio::sync::Mutex as AsyncMutex;

impl CascadePeerSession {
    pub fn new(cache_dir: Option<PathBuf>) -> Result<Self> {
        let root = tempfile::Builder::new()
            .prefix(".modsync-cascade-dl-")
            .tempdir()?;
        let seed_root = tempfile::Builder::new()
            .prefix(".modsync-cascade-seed-")
            .tempdir()?;
        let runtime = tokio::runtime::Runtime::new()?;
        let health = TransportHealthStore::open(cache_dir.as_deref());
        Ok(Self {
            root,
            seed_root,
            runtime,
            fd_pool: Arc::new(ReadOnlyFdPool::new(MAX_READ_ONLY_FDS)),
            health,
            cache_dir,
            i2p: AsyncMutex::new(None),
            clearnet: AsyncMutex::new(None),
            enrolled: Mutex::new(HashSet::new()),
        })
    }

    async fn get_or_start_i2p(&self, policy: &PeerPolicy) -> Result<(Arc<Session>, Vec<String>)> {
        let mut guard = self.i2p.lock().await;
        if let Some(active) = guard.as_ref() {
            return Ok((active.session.clone(), active.trackers.clone()));
        }
        let netdb_dir = self
            .cache_dir
            .as_deref()
            .and_then(|d| d.parent().map(|p| p.join("i2p-netdb")))
            .or_else(|| policy.share_root.parent().map(|p| p.join("i2p-netdb")));
        let bridge = crate::overlay_transport::I2pLoopbackBridge::start(netdb_dir).await?;
        let trackers = bridge.local_trackers().to_vec();
        let session = i2p_session_configured(
            self.root.path().to_path_buf(),
            policy.capped_upload(),
            Some(i2p_download_peer_options()),
            !policy.upload_while_downloading,
            Some(16),
            &bridge,
        )
        .await?;
        let out = (session.clone(), trackers.clone());
        *guard = Some(ActiveI2pTier {
            _bridge: bridge,
            trackers,
            session,
        });
        Ok(out)
    }

    async fn get_or_start_clearnet(&self, policy: &PeerPolicy) -> Result<Arc<Session>> {
        let mut guard = self.clearnet.lock().await;
        if let Some(session) = guard.as_ref() {
            return Ok(session.clone());
        }
        let session = outbound_clearnet_session(
            self.root.path().to_path_buf(),
            &policy.trackers,
            policy.capped_upload(),
            !policy.upload_while_downloading,
            Some(16),
        )
        .await?;
        *guard = Some(session.clone());
        Ok(session)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn fetch_authored(
        &self,
        authored: AuthoredTorrent<'_>,
        destination: &Path,
        sha256: &str,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        options: &crate::archive::Options,
        mut on: impl FnMut(PeerProgress),
    ) -> Result<String> {
        let started = std::time::Instant::now();
        let mut max_bytes = 0u64;
        let result = self.fetch_authored_inner(
            authored,
            destination,
            sha256,
            policy,
            cancelled,
            options,
            |update| {
                if let PeerProgress::Transferring {
                    bytes: observed, ..
                } = &update
                {
                    max_bytes = max_bytes.max(*observed);
                }
                on(update);
            },
        );
        let error = result.as_ref().err().map(|e| format!("{e:#}"));
        crate::telemetry::global().record_download(
            &destination
                .file_name()
                .unwrap_or_default()
                .to_string_lossy(),
            result.is_ok(),
            started.elapsed(),
            max_bytes,
            Some("peer"),
            error.as_deref(),
        );
        result
    }

    #[allow(clippy::too_many_arguments)]
    fn fetch_authored_inner(
        &self,
        authored: AuthoredTorrent<'_>,
        destination: &Path,
        sha256: &str,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        options: &crate::archive::Options,
        mut on: impl FnMut(PeerProgress),
    ) -> Result<String> {
        ensure!(!destination.exists(), "Download destination already exists");
        ensure!(
            sha256.len() == 64 && sha256.bytes().all(|b| b.is_ascii_hexdigit()),
            "A 64-digit SHA-256 is required"
        );
        ensure!(!cancelled.load(Ordering::Relaxed), "Download cancelled");

        let magnet = sanitize_magnet(authored.magnet, &policy.all_trackers)?;
        let info = authored
            .torrent_info
            .map(|bytes| check_torrent_info(bytes, &magnet.info_hash))
            .transpose()?;
        let hint_name = info
            .as_ref()
            .map(|i| i.name.as_str())
            .or(magnet.name.as_deref());
        let cipher = resolve_stream_cipher(&magnet.info_hash, sha256, hint_name)?;
        let is_encrypted = cipher.is_some();

        let tiers = self.health.plan_tiers(is_encrypted);
        if tiers.is_empty() {
            return Err(PeerUnavailable::NoPeerSource.into());
        }

        let parent = destination
            .parent()
            .context("Choose a destination folder")?;
        let mut last_error: Option<anyhow::Error> = None;

        for tier in tiers {
            if cancelled.load(Ordering::Relaxed) {
                anyhow::bail!("Download cancelled");
            }
            let download_dir = self
                .root
                .path()
                .join(uuid::Uuid::new_v4().simple().to_string());
            std::fs::create_dir_all(&download_dir)?;
            let _cleanup = TempDirGuard(&download_dir);

            let tier_started = std::time::Instant::now();
            let attempt = match tier {
                TransportTier::ClearnetOutbound => self.try_clearnet_tier(
                    authored,
                    &magnet,
                    info.as_ref(),
                    parent,
                    &download_dir,
                    policy,
                    cancelled,
                    &mut on,
                ),
                TransportTier::I2p => self.try_i2p_tier(
                    authored,
                    &magnet,
                    info.as_ref(),
                    parent,
                    &download_dir,
                    policy,
                    cancelled,
                    &mut on,
                ),
                TransportTier::Socks5 => self.try_socks5_tier(
                    authored,
                    &magnet,
                    info.as_ref(),
                    &download_dir,
                    policy,
                    cancelled,
                    &mut on,
                ),
            };

            match attempt {
                Ok((connect_ms, good_proxy)) => {
                    on(PeerProgress::Verifying);
                    let file = only_file(&download_dir)?;
                    let torrent_name = info
                        .as_ref()
                        .map(|i| i.name.as_str())
                        .or_else(|| file.file_name().and_then(|n| n.to_str()));
                    let resolved_cipher =
                        resolve_stream_cipher(&magnet.info_hash, sha256, torrent_name)?;
                    if matches!(
                        tier,
                        TransportTier::ClearnetOutbound | TransportTier::Socks5
                    ) {
                        ensure!(
                            resolved_cipher.is_some(),
                            "Refusing unencrypted payload over clearnet/proxy default cascade"
                        );
                    }
                    let file_len = std::fs::metadata(&file)?.len();
                    publish_with_cipher(
                        &file,
                        destination,
                        sha256,
                        resolved_cipher,
                        cancelled,
                        options,
                    )?;
                    self.health.record_success(
                        tier,
                        file_len,
                        tier_started.elapsed(),
                        connect_ms,
                        good_proxy,
                    );
                    if policy.upload_while_downloading || policy.keep_sharing {
                        self.enroll_seed(destination, authored, sha256, &magnet.all_trackers);
                    }
                    return Ok(sha256.to_ascii_lowercase());
                }
                Err(error) => {
                    if cancelled.load(Ordering::Relaxed) {
                        return Err(error);
                    }
                    self.health.record_failure(tier);
                    last_error = Some(error);
                }
            }
        }

        Err(last_error.unwrap_or_else(|| PeerUnavailable::Stalled.into()))
    }

    #[allow(clippy::too_many_arguments)]
    fn try_clearnet_tier(
        &self,
        authored: AuthoredTorrent<'_>,
        magnet: &SanitizedMagnet,
        info: Option<&CheckedInfo>,
        parent: &Path,
        download_dir: &Path,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        on: &mut dyn FnMut(PeerProgress),
    ) -> Result<(f64, Option<SocketAddr>)> {
        let zero_peer_timeout = env_timeout_secs("MODSYNC_CLEARNET_ZERO_PEER_TIMEOUT_SECS", 12);
        let stall_timeout = Duration::from_secs(60);
        let http_trk = http_trackers(magnet.all_trackers.iter().cloned());
        let all_trk = magnet.all_trackers.clone();
        let info_hash = magnet.info_hash.clone();
        let left_bytes = info.map_or(1024 * 1024, |i| i.length);

        self.runtime.block_on(async {
            let connect_start = std::time::Instant::now();
            let session = self.get_or_start_clearnet(policy).await?;
            let udp_peers = announce_udp_trackers_connected(&all_trk, &info_hash, left_bytes).await;
            if http_trk.is_empty() && udp_peers.is_empty() {
                return Err(PeerUnavailable::NoPeerSource.into());
            }
            let connect_ms = connect_start.elapsed().as_secs_f64() * 1000.0;
            run_session_download(
                &session,
                authored,
                info,
                &info_hash,
                parent,
                download_dir,
                &http_trk,
                &udp_peers,
                zero_peer_timeout,
                stall_timeout,
                SocketAddr::from(([127, 0, 0, 1], 0)),
                cancelled,
                on,
            )
            .await?;
            Ok((connect_ms, None))
        })
    }

    #[allow(clippy::too_many_arguments)]
    fn try_i2p_tier(
        &self,
        authored: AuthoredTorrent<'_>,
        magnet: &SanitizedMagnet,
        info: Option<&CheckedInfo>,
        parent: &Path,
        download_dir: &Path,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        on: &mut dyn FnMut(PeerProgress),
    ) -> Result<(f64, Option<SocketAddr>)> {
        let zero_peer_timeout = env_timeout_secs("MODSYNC_I2P_ZERO_PEER_TIMEOUT_SECS", 25);
        let stall_timeout = Duration::from_secs(120);
        let info_hash = magnet.info_hash.clone();

        self.runtime.block_on(async {
            let connect_start = std::time::Instant::now();
            let (session, i2p_trackers) = self.get_or_start_i2p(policy).await?;
            let connect_ms = connect_start.elapsed().as_secs_f64() * 1000.0;
            let reported = session
                .listen_addr()
                .unwrap_or_else(|| SocketAddr::from(([127, 0, 0, 1], 0)));
            run_session_download(
                &session,
                authored,
                info,
                &info_hash,
                parent,
                download_dir,
                &i2p_trackers,
                &[],
                zero_peer_timeout,
                stall_timeout,
                reported,
                cancelled,
                on,
            )
            .await?;
            Ok((connect_ms, None))
        })
    }

    #[allow(clippy::too_many_arguments)]
    fn try_socks5_tier(
        &self,
        authored: AuthoredTorrent<'_>,
        magnet: &SanitizedMagnet,
        info: Option<&CheckedInfo>,
        download_dir: &Path,
        policy: &PeerPolicy,
        cancelled: &AtomicBool,
        on: &mut dyn FnMut(PeerProgress),
    ) -> Result<(f64, Option<SocketAddr>)> {
        let http_trk = http_trackers(magnet.trackers.iter().cloned());
        let targets = HealthTarget::from_sources(&http_trk, &[]);
        if targets.is_empty() {
            return Err(PeerUnavailable::NoPeerSource.into());
        }
        let list_url = std::env::var("MODSYNC_SOCKS5_LIST_URL")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| Some(DEFAULT_PROXY_LIST_URL.to_owned()));
        let mut pool = ProxyPool::new(
            self.health.last_good_proxies(),
            list_url,
            self.cache_dir.clone(),
        );
        pool.max_attempts = 4;
        pool.connect_timeout = Duration::from_secs(3);

        let zero_peer_timeout = env_timeout_secs("MODSYNC_SOCKS5_ZERO_PEER_TIMEOUT_SECS", 25);
        let stall_timeout = Duration::from_secs(60);

        let connect_start = std::time::Instant::now();
        let Some(proxy) = pool.next_healthy_cancelled(&targets, cancelled) else {
            return Err(PeerUnavailable::NoWorkingProxy.into());
        };
        let connect_ms = connect_start.elapsed().as_secs_f64() * 1000.0;

        self.runtime.block_on(async {
            let session = proxied_session(
                download_dir.to_path_buf(),
                proxy,
                &http_trk,
                policy.capped_upload(),
                !policy.upload_while_downloading,
            )
            .await?;
            let res = run_session_download(
                &session,
                authored,
                info,
                &magnet.info_hash,
                download_dir,
                download_dir,
                &http_trk,
                &[],
                zero_peer_timeout,
                stall_timeout,
                proxy.address(),
                cancelled,
                on,
            )
            .await;
            session.stop().await;
            res?;
            Ok((connect_ms, Some(proxy.address())))
        })
    }

    pub fn enroll_seed(
        &self,
        path: &Path,
        authored: AuthoredTorrent<'_>,
        sha256: &str,
        extra_trackers: &[String],
    ) {
        if !path.is_file() {
            return;
        }
        let Ok(magnet) = sanitize_magnet(authored.magnet, extra_trackers) else {
            return;
        };
        if !self
            .enrolled
            .lock()
            .unwrap()
            .insert(magnet.info_hash.clone())
        {
            return;
        }
        let Some(info_bytes) = authored
            .torrent_info
            .map(|b| b.to_vec())
            .or_else(|| rebuild_encrypted_single_info(path, sha256, &AtomicBool::new(false)).ok())
        else {
            return;
        };
        let Ok(checked) = check_torrent_info(&info_bytes, &magnet.info_hash) else {
            return;
        };
        let Ok(cipher) = resolve_stream_cipher(&magnet.info_hash, sha256, Some(&checked.name))
        else {
            return;
        };
        let Ok(meta) = std::fs::symlink_metadata(path) else {
            return;
        };
        if !meta.file_type().is_file() || meta.len() != checked.length {
            return;
        }
        let path_owned = path.to_path_buf();
        let fd_pool = self.fd_pool.clone();
        let seed_folder = self.seed_root.path().to_string_lossy().into_owned();
        let http_trk = http_trackers(magnet.all_trackers.iter().cloned());

        let _ = self.runtime.block_on(async {
            if let Some(i2p) = self.i2p.lock().await.as_ref() {
                let storage = ReadOnlyFileStorageFactory::new(
                    path_owned.clone(),
                    checked.length,
                    cipher,
                    fd_pool.clone(),
                );
                let _ = i2p
                    .session
                    .add_torrent(
                        AddTorrent::from_bytes(checked.torrent.clone()),
                        Some(librqbit::AddTorrentOptions {
                            paused: false,
                            overwrite: true,
                            output_folder: Some(seed_folder.clone()),
                            trackers: (!i2p.trackers.is_empty()).then(|| i2p.trackers.clone()),
                            storage_factory: Some(librqbit::storage::StorageFactoryExt::boxed(
                                storage,
                            )),
                            ..Default::default()
                        }),
                    )
                    .await;
            }
            if cipher.is_some()
                && let Some(clearnet) = self.clearnet.lock().await.as_ref()
            {
                let storage =
                    ReadOnlyFileStorageFactory::new(path_owned, checked.length, cipher, fd_pool);
                let _ = clearnet
                    .add_torrent(
                        AddTorrent::from_bytes(checked.torrent),
                        Some(librqbit::AddTorrentOptions {
                            paused: false,
                            overwrite: true,
                            output_folder: Some(seed_folder),
                            trackers: (!http_trk.is_empty()).then_some(http_trk),
                            storage_factory: Some(librqbit::storage::StorageFactoryExt::boxed(
                                storage,
                            )),
                            ..Default::default()
                        }),
                    )
                    .await;
            }
            Ok::<_, anyhow::Error>(())
        });
    }
}

impl Drop for CascadePeerSession {
    fn drop(&mut self) {
        self.runtime.block_on(async {
            if let Some(clearnet) = self.clearnet.lock().await.take() {
                clearnet.stop().await;
            }
            if let Some(i2p) = self.i2p.lock().await.take() {
                i2p.session.stop().await;
            }
        });
    }
}

#[allow(clippy::too_many_arguments)]
async fn run_session_download(
    session: &Arc<Session>,
    authored: AuthoredTorrent<'_>,
    info: Option<&CheckedInfo>,
    info_hash: &str,
    space_check_dir: &Path,
    download_dir: &Path,
    trackers: &[String],
    initial_peers: &[SocketAddr],
    zero_peer_timeout: Duration,
    stall_timeout: Duration,
    reported_addr: SocketAddr,
    cancelled: &AtomicBool,
    on: &mut dyn FnMut(PeerProgress),
) -> Result<()> {
    let download_folder = download_dir.to_string_lossy().into_owned();
    let add_opts = || librqbit::AddTorrentOptions {
        overwrite: true,
        output_folder: Some(download_folder.clone()),
        trackers: (!trackers.is_empty()).then(|| trackers.to_vec()),
        initial_peers: (!initial_peers.is_empty()).then(|| initial_peers.to_vec()),
        ..Default::default()
    };
    let add_fut = async {
        let bytes = match info {
            Some(checked) => checked.torrent.clone(),
            None => {
                resolve_checked_info(
                    session,
                    AddTorrent::from_url({
                        let mut magnet =
                            reqwest::Url::parse(&sanitize_magnet(authored.magnet, &[])?.uri)?;
                        // Only the selected transport's trackers may enter metadata discovery.
                        magnet
                            .query_pairs_mut()
                            .clear()
                            .append_pair("xt", &format!("urn:btih:{info_hash}"));
                        for tracker in trackers {
                            magnet.query_pairs_mut().append_pair("tr", tracker);
                        }
                        magnet.to_string()
                    }),
                    add_opts(),
                    info_hash,
                    space_check_dir,
                )
                .await?
                .torrent
            }
        };
        session
            .add_torrent(AddTorrent::from_bytes(bytes), Some(add_opts()))
            .await
    };
    let handle = tokio::select! {
        added = add_fut => added?.into_handle().context("Torrent did not start")?,
        _ = wait_for_cancel(cancelled) => anyhow::bail!("Download cancelled"),
        _ = tokio::time::sleep(zero_peer_timeout) => {
            return Err(PeerUnavailable::Stalled.into());
        }
    };

    type ProgressSnapshot = (u64, Option<u64>, Option<u32>);
    let started = std::time::Instant::now();
    let mut ever_connected = false;
    let mut last_activity = u64::MAX;
    let mut last_change = std::time::Instant::now();
    let mut last_reported: Option<(ProgressSnapshot, std::time::Instant)> = None;

    let res: Result<()> = loop {
        let stats = handle.stats();
        if let Some(error) = &stats.error {
            break Err(anyhow::anyhow!("Torrent failed: {error}"));
        }
        let total = (stats.total_bytes > 0).then_some(stats.total_bytes);
        let peers = stats.live.as_ref().map(|l| l.snapshot.peer_stats.live);
        if peers.unwrap_or(0) > 0 {
            ever_connected = true;
        }
        let snapshot = (stats.progress_bytes, total, peers);
        let should_emit = match &last_reported {
            Some((prev, prev_at)) => {
                *prev != snapshot || prev_at.elapsed() >= Duration::from_secs(5)
            }
            None => true,
        };
        if should_emit {
            on(PeerProgress::Transferring {
                bytes: stats.progress_bytes,
                total,
                peers,
                proxy: reported_addr,
            });
            last_reported = Some((snapshot, std::time::Instant::now()));
        }
        if stats.finished {
            break Ok(());
        }
        let fetched = stats
            .live
            .as_ref()
            .map_or(0, |live| live.snapshot.fetched_bytes);
        let activity = stats.progress_bytes.max(fetched);
        if activity > 0 {
            ever_connected = true;
        }
        if activity != last_activity {
            last_activity = activity;
            last_change = std::time::Instant::now();
        } else if (!ever_connected && started.elapsed() >= zero_peer_timeout)
            || last_change.elapsed() >= stall_timeout
        {
            break Err(PeerUnavailable::Stalled.into());
        }
        tokio::select! {
            _ = tokio::time::sleep(pause()) => {}
            _ = wait_for_cancel(cancelled) => break Err(anyhow::anyhow!("Download cancelled")),
        }
    };
    let _ = session.delete(handle.id().into(), false).await;
    res
}

/// Persistent concurrent zero-copy background seeder owned by `peer_sharing::Controller`.
/// Serves up to `MAX_READ_ONLY_FDS` verified archives concurrently on one shared Tokio
/// runtime + one shared `librqbit::Session` without duplicating any archive bytes on disk.
pub(crate) struct SeedEngine {
    runtime: tokio::runtime::Runtime,
    session_root: tempfile::TempDir,
    _i2p: Option<crate::overlay_transport::I2pLoopbackBridge>,
    session: Arc<Session>,
    fd_pool: Arc<ReadOnlyFdPool>,
    trackers: Vec<String>,
    all_trackers: Vec<String>,
    encrypted_only: bool,
    active: Mutex<BTreeMap<String, ActiveSeedTorrent>>,
}

struct ActiveSeedTorrent {
    seed: SeedHandle,
    leases: Vec<Arc<Mutex<u64>>>,
}

struct SeedUploadAccounting {
    observed: u64,
    owner: Arc<Mutex<u64>>,
}

#[derive(Clone)]
pub(crate) struct SeedHandle {
    handle: Arc<librqbit::ManagedTorrent>,
    info_hash: String,
    accounting: Arc<Mutex<SeedUploadAccounting>>,
    credited: Arc<Mutex<u64>>,
}

impl SeedHandle {
    pub(crate) fn uploaded_bytes(&self) -> u64 {
        let mut accounted = self.accounting.lock().unwrap();
        let now = self.handle.stats().uploaded_bytes;
        {
            let mut owner = accounted.owner.lock().unwrap();
            *owner = owner.saturating_add(now.saturating_sub(accounted.observed));
        }
        accounted.observed = now;
        *self.credited.lock().unwrap()
    }

    pub(crate) fn has_error(&self) -> bool {
        self.handle.stats().error.is_some()
    }
}

impl SeedEngine {
    pub(crate) fn start(
        policy: &PeerPolicy,
        cache_dir: &Path,
        cancelled: &AtomicBool,
    ) -> Result<Self> {
        ensure!(
            !cancelled.load(Ordering::Acquire),
            "Sharing startup cancelled"
        );
        let session_root = tempfile::Builder::new()
            .prefix(".modsync-concurrent-seed-")
            .tempdir()?;
        let fd_pool = Arc::new(ReadOnlyFdPool::new(MAX_READ_ONLY_FDS));
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()?;

        if !policy.is_direct() {
            let targets = HealthTarget::from_sources(&policy.trackers, &policy.extra_peers);
            if targets.is_empty() {
                return Err(PeerUnavailable::NoPeerSource.into());
            }
            let Some(proxy) = policy.proxy.next_healthy_cancelled(&targets, cancelled) else {
                return Err(PeerUnavailable::NoWorkingProxy.into());
            };
            let folder = session_root.path().to_path_buf();
            let session = runtime.block_on(proxied_session(
                folder,
                proxy,
                &policy.trackers,
                policy.capped_upload(),
                false,
            ))?;
            return Ok(Self {
                runtime,
                session_root,
                _i2p: None,
                session,
                fd_pool,
                trackers: policy.trackers.clone(),
                all_trackers: policy.trackers.clone(),
                encrypted_only: false,
                active: Mutex::new(BTreeMap::new()),
            });
        }

        let folder = session_root.path().to_path_buf();
        if use_i2p_transport(&policy.extra_peers) {
            let netdb_dir = cache_dir.parent().map(|p| p.join("i2p-netdb"));
            let started = runtime.block_on(async {
                match crate::overlay_transport::I2pLoopbackBridge::start(netdb_dir).await {
                    Ok(bridge) => {
                        let trk = bridge.local_trackers().to_vec();
                        let sess = i2p_session_configured(
                            folder.clone(),
                            policy.capped_upload(),
                            Some(sharing_peer_options()),
                            false,
                            Some(16),
                            &bridge,
                        )
                        .await?;
                        Ok::<_, anyhow::Error>((Some(bridge), sess, trk, false))
                    }
                    Err(_) => {
                        let http_trk = http_trackers(policy.all_trackers.iter().cloned());
                        let sess = outbound_clearnet_session(
                            folder,
                            &http_trk,
                            policy.capped_upload(),
                            false,
                            Some(16),
                        )
                        .await?;
                        Ok((None, sess, http_trk, true))
                    }
                }
            })?;
            return Ok(Self {
                runtime,
                session_root,
                _i2p: started.0,
                session: started.1,
                fd_pool,
                trackers: started.2,
                all_trackers: policy.all_trackers.clone(),
                encrypted_only: started.3,
                active: Mutex::new(BTreeMap::new()),
            });
        }

        let session = runtime.block_on(direct_session_configured(
            folder,
            0,
            policy.capped_upload(),
            Some(sharing_peer_options()),
            false,
            &policy.all_trackers,
            Some(16),
        ))?;
        Ok(Self {
            runtime,
            session_root,
            _i2p: None,
            session,
            fd_pool,
            trackers: policy.all_trackers.clone(),
            all_trackers: policy.all_trackers.clone(),
            encrypted_only: false,
            active: Mutex::new(BTreeMap::new()),
        })
    }

    pub(crate) fn add_verified(
        &self,
        archive_path: PathBuf,
        info_hash: &str,
        sha256: &str,
        checked: CheckedInfo,
        extra_peers: &[SocketAddr],
        cancelled: &AtomicBool,
    ) -> Result<Option<SeedHandle>> {
        let mut active = self.active.lock().unwrap();
        let identity = info_hash.to_ascii_lowercase();
        if let Some(existing) = active.get_mut(&identity) {
            let mut lease = existing.seed.clone();
            lease.credited = Arc::new(Mutex::new(0));
            existing.leases.push(lease.credited.clone());
            return Ok(Some(lease));
        }
        let cipher = resolve_stream_cipher(info_hash, sha256, Some(&checked.name))?;
        if self.encrypted_only && cipher.is_none() {
            return Ok(None);
        }
        let storage = librqbit::storage::StorageFactoryExt::boxed(ReadOnlyFileStorageFactory::new(
            archive_path,
            checked.length,
            cipher,
            self.fd_pool.clone(),
        ));
        let folder = self.session_root.path().to_string_lossy().into_owned();
        let trackers = self.trackers.clone();
        let all_trk = self.all_trackers.clone();
        let ih_owned = info_hash.to_owned();
        let encrypted_clearnet = self.encrypted_only;
        let peers_owned = extra_peers.to_vec();

        let handle = self.runtime.block_on(async {
            let mut init_peers = peers_owned;
            if encrypted_clearnet {
                let udp = announce_udp_trackers_connected(&all_trk, &ih_owned, 0).await;
                init_peers.extend(udp);
            }
            let added = self
                .session
                .add_torrent(
                    AddTorrent::from_bytes(checked.torrent),
                    Some(librqbit::AddTorrentOptions {
                        paused: true,
                        overwrite: true,
                        output_folder: Some(folder),
                        trackers: (!trackers.is_empty()).then_some(trackers),
                        storage_factory: Some(storage),
                        initial_peers: (!init_peers.is_empty()).then_some(init_peers),
                        ..Default::default()
                    }),
                )
                .await?;
            let added = match added {
                librqbit::AddTorrentResponse::Added(_, handle) => handle,
                librqbit::AddTorrentResponse::AlreadyManaged(_, _) => {
                    anyhow::bail!("Torrent is managed without a sharing ownership record")
                }
                librqbit::AddTorrentResponse::ListOnly(_) => anyhow::bail!("Torrent did not start"),
            };
            loop {
                let stats = added.stats();
                if let Some(error) = &stats.error {
                    let _ = self.session.delete(added.id().into(), false).await;
                    anyhow::bail!("Torrent failed: {error}");
                }
                if !matches!(
                    stats.state,
                    librqbit::TorrentStatsState::Initializing { .. }
                ) {
                    if !stats.finished || stats.progress_bytes != stats.total_bytes {
                        let _ = self.session.delete(added.id().into(), false).await;
                        anyhow::bail!("The archive does not match the authored torrent pieces");
                    }
                    break;
                }
                if cancelled.load(Ordering::Acquire) {
                    let _ = self.session.delete(added.id().into(), false).await;
                    anyhow::bail!("Sharing preparation cancelled");
                }
                tokio::time::sleep(pause()).await;
            }
            self.session.unpause(&added).await?;
            Ok::<_, anyhow::Error>(added)
        })?;
        let credited = Arc::new(Mutex::new(0));
        let seed = SeedHandle {
            handle,
            info_hash: identity.clone(),
            accounting: Arc::new(Mutex::new(SeedUploadAccounting {
                observed: 0,
                owner: credited.clone(),
            })),
            credited,
        };
        active.insert(
            identity,
            ActiveSeedTorrent {
                seed: seed.clone(),
                leases: vec![seed.credited.clone()],
            },
        );
        Ok(Some(seed))
    }

    pub(crate) fn remove(&self, seed: &SeedHandle) {
        let mut active = self.active.lock().unwrap();
        let Some(entry) = active.get_mut(&seed.info_hash) else {
            return;
        };
        let Some(index) = entry
            .leases
            .iter()
            .position(|lease| Arc::ptr_eq(lease, &seed.credited))
        else {
            return;
        };
        // Settle all bytes against the current owner before transferring ownership.
        seed.uploaded_bytes();
        entry.leases.remove(index);
        if let Some(next) = entry.leases.first() {
            let mut accounting = seed.accounting.lock().unwrap();
            if Arc::ptr_eq(&accounting.owner, &seed.credited) {
                accounting.owner = next.clone();
            }
        } else {
            active.remove(&seed.info_hash);
            let id = seed.handle.id();
            let _ = self.runtime.block_on(self.session.delete(id.into(), false));
        }
    }

    pub(crate) fn stop(&self) {
        self.runtime.block_on(self.session.stop());
    }
}

pub(crate) fn resolve_checked_info_for_seed(
    archive: &Path,
    magnet_raw: &str,
    torrent_info: Option<&[u8]>,
    sha256: &str,
    cancelled: &AtomicBool,
) -> Result<CheckedInfo> {
    let magnet = sanitize_magnet(magnet_raw, &[])?;
    if let Some(bytes) = torrent_info {
        return check_torrent_info(bytes, &magnet.info_hash);
    }
    let local_name = archive
        .file_name()
        .and_then(|n| n.to_str())
        .context("Share archive needs a UTF-8 file name")?;
    let name = magnet.name.as_deref().unwrap_or(local_name);
    ensure!(safe_file_name(name), "Unsafe archive name: {name}");
    if resolve_stream_cipher(&magnet.info_hash, sha256, Some(name))?.is_some()
        || magnet.name.is_none()
    {
        let rebuilt = rebuild_encrypted_single_info(archive, sha256, cancelled)?;
        if let Ok(checked) = check_torrent_info(&rebuilt, &magnet.info_hash) {
            return Ok(checked);
        }
    }
    let rebuilt = rebuild_single_info(archive, name, cancelled)?;
    check_torrent_info(&rebuilt, &magnet.info_hash)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn torrent_payload_must_be_one_archive() {
        let root = tempfile::tempdir().unwrap();
        assert!(only_file(root.path()).is_err());
        std::fs::write(root.path().join("one.zip"), b"one").unwrap();
        assert_eq!(only_file(root.path()).unwrap(), root.path().join("one.zip"));
        std::fs::write(root.path().join("two.zip"), b"two").unwrap();
        assert!(only_file(root.path()).is_err());
    }
}
