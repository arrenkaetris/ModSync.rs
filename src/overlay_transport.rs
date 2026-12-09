//! Loopback overlay transport adapter.

use anyhow::{Context, Result, bail, ensure};
use emissary_core::{
    BandwidthConfig, Config, ExploratoryConfig, Ntcp2Config, Profile, SamConfig, TransitConfig,
    crypto::base32_encode,
    router::Router,
    runtime::{
        AsyncRead as EmissaryAsyncRead, AsyncWrite as EmissaryAsyncWrite, Counter, Gauge,
        Histogram, Instant as EmissaryInstant, JoinSet as EmissaryJoinSet, MetricType,
        MetricsHandle, Runtime as EmissaryRuntime, Storage as EmissaryStorage,
        TcpListener as EmissaryTcpListener, TcpStream as EmissaryTcpStream,
        UdpSocket as EmissaryUdpSocket,
    },
};
use futures::Stream;
use rand::RngExt;
use sha2::{Digest, Sha256};
use socket2::{Domain, Protocol, Socket, Type};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    future::Future,
    io::{Cursor, Read, Write},
    net::{Ipv4Addr, Ipv6Addr, SocketAddr},
    path::{Path, PathBuf},
    pin::{Pin, pin},
    sync::{
        Arc, OnceLock, RwLock,
        atomic::{AtomicU64, Ordering},
    },
    task::{Context as TaskContext, Poll, Waker},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader, ReadBuf},
    net::{TcpListener, TcpStream, UdpSocket},
    sync::Mutex as AsyncMutex,
    task,
    time::{Instant, Sleep},
};
use tokio_util::compat::{Compat, TokioAsyncReadCompatExt, TokioAsyncWriteCompatExt};
use yosemite::{DestinationKind, Session as SamSession, SessionOptions, style};

/// Verified public I2P OpenTrackers addressed by immutable `.b32.i2p` hashes (no hosts.txt lookup).
pub const DEFAULT_I2P_TRACKERS: [&str; 2] = [
    "http://w7tpbzncbcocrqtwwm3nezhnnsw4ozadvi2hmvzdhrqzfxfum7wa.b32.i2p/a",
    "http://punzipidirfqspstvzpj6gb4tkuykqp6quurj6e23bgxcxhdoe7q.b32.i2p/a",
];

const RESEED_URLS: [&str; 7] = [
    "https://reseed.stormycloud.org/i2pseeds.su3",
    "https://reseed-pl.i2pd.xyz/i2pseeds.su3",
    "https://reseed-fr.i2pd.xyz/i2pseeds.su3",
    "https://reseed.i2pgit.org/i2pseeds.su3",
    "https://reseed.diva.exchange/i2pseeds.su3",
    "https://i2p.novg.net/i2pseeds.su3",
    "https://reseed2.i2p.net/i2pseeds.su3",
];

const MIN_NETDB_INFOS: usize = 40;
const MAX_NETDB_INFO_BYTES: usize = 16 * 1024;
const NETDB_MAX_AGE_SECS: u64 = 7 * 24 * 60 * 60;
const MAX_SU3_BYTES: u64 = 16 * 1024 * 1024;
const MAX_TRACKER_BODY_BYTES: usize = 4 * 1024 * 1024;

// ---------------------------------------------------------------------------
// Minimal pure-Tokio Runtime + Storage implementation for `emissary-core`.
// ---------------------------------------------------------------------------

#[derive(Default, Clone)]
pub(crate) struct TokioI2pRuntime;

pub(crate) struct TokioI2pTcpStream(Compat<TcpStream>);

impl TokioI2pTcpStream {
    fn new(stream: TcpStream) -> Self {
        let stream = TokioAsyncReadCompatExt::compat(stream).into_inner();
        let stream = TokioAsyncWriteCompatExt::compat_write(stream);
        Self(stream)
    }
}

impl EmissaryAsyncRead for TokioI2pTcpStream {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
        buf: &mut [u8],
    ) -> Poll<emissary_core::Result<usize>> {
        let pinned = pin!(&mut self.0);
        match futures::ready!(futures::AsyncRead::poll_read(pinned, cx, buf)) {
            Ok(n) => Poll::Ready(Ok(n)),
            Err(error) => Poll::Ready(Err(emissary_core::Error::Custom(error.to_string()))),
        }
    }
}

impl EmissaryAsyncWrite for TokioI2pTcpStream {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
        buf: &[u8],
    ) -> Poll<emissary_core::Result<usize>> {
        let pinned = pin!(&mut self.0);
        match futures::ready!(futures::AsyncWrite::poll_write(pinned, cx, buf)) {
            Ok(n) => Poll::Ready(Ok(n)),
            Err(error) => Poll::Ready(Err(emissary_core::Error::Custom(error.to_string()))),
        }
    }

    fn poll_flush(
        mut self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
    ) -> Poll<emissary_core::Result<()>> {
        let pinned = pin!(&mut self.0);
        match futures::ready!(futures::AsyncWrite::poll_flush(pinned, cx)) {
            Ok(()) => Poll::Ready(Ok(())),
            Err(error) => Poll::Ready(Err(emissary_core::Error::Custom(error.to_string()))),
        }
    }

    fn poll_close(
        mut self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
    ) -> Poll<emissary_core::Result<()>> {
        let pinned = pin!(&mut self.0);
        match futures::ready!(futures::AsyncWrite::poll_close(pinned, cx)) {
            Ok(()) => Poll::Ready(Ok(())),
            Err(error) => Poll::Ready(Err(emissary_core::Error::Custom(error.to_string()))),
        }
    }
}

impl EmissaryTcpStream for TokioI2pTcpStream {
    async fn connect(address: SocketAddr) -> Option<Self> {
        match tokio::time::timeout(Duration::from_secs(10), TcpStream::connect(address)).await {
            Ok(Ok(stream)) => {
                let _ = stream.set_nodelay(true);
                Some(Self::new(stream))
            }
            _ => None,
        }
    }
}

pub(crate) struct TokioI2pTcpListener(TcpListener);

fn loopback_only_addr(address: SocketAddr) -> SocketAddr {
    match address {
        SocketAddr::V4(v4) if v4.ip().is_unspecified() => {
            SocketAddr::from((Ipv4Addr::LOCALHOST, v4.port()))
        }
        SocketAddr::V6(v6) if v6.ip().is_unspecified() => {
            SocketAddr::from((Ipv6Addr::LOCALHOST, v6.port()))
        }
        other => other,
    }
}

impl EmissaryTcpListener<TokioI2pTcpStream> for TokioI2pTcpListener {
    async fn bind(address: SocketAddr) -> Option<Self> {
        // Remap any wildcard listener (`0.0.0.0`/`[::]`) to loopback so Windows Defender
        // and macOS Application Firewall never prompt on client-only router startup.
        let address = loopback_only_addr(address);
        let socket = match address {
            SocketAddr::V4(_) => {
                Socket::new(Domain::IPV4, Type::STREAM, Some(Protocol::TCP)).ok()?
            }
            SocketAddr::V6(_) => {
                let sock = Socket::new(Domain::IPV6, Type::STREAM, Some(Protocol::TCP)).ok()?;
                sock.set_only_v6(true).ok()?;
                sock
            }
        };
        socket.set_reuse_address(true).ok()?;
        socket.set_nonblocking(true).ok()?;
        socket.bind(&address.into()).ok()?;
        socket.listen(128).ok()?;
        TcpListener::from_std(std::net::TcpListener::from(socket))
            .ok()
            .map(TokioI2pTcpListener)
    }

    fn poll_accept(
        &mut self,
        cx: &mut TaskContext<'_>,
    ) -> Poll<Option<(TokioI2pTcpStream, SocketAddr)>> {
        match futures::ready!(self.0.poll_accept(cx)) {
            Ok((stream, addr)) => {
                let _ = stream.set_nodelay(true);
                Poll::Ready(Some((TokioI2pTcpStream::new(stream), addr)))
            }
            Err(_) => Poll::Ready(None),
        }
    }

    fn local_address(&self) -> Option<SocketAddr> {
        self.0.local_addr().ok()
    }
}

#[derive(Clone)]
pub(crate) struct TokioI2pUdpSocket {
    socket: Arc<UdpSocket>,
    mtu: usize,
}

impl EmissaryUdpSocket for TokioI2pUdpSocket {
    fn bind(address: SocketAddr) -> impl Future<Output = Option<Self>> {
        Self::bind_with_mtu(address, 1500)
    }

    async fn bind_with_mtu(address: SocketAddr, mtu: usize) -> Option<Self> {
        let address = loopback_only_addr(address);
        let socket = match address {
            SocketAddr::V4(_) => {
                Socket::new(Domain::IPV4, Type::DGRAM, Some(Protocol::UDP)).ok()?
            }
            SocketAddr::V6(_) => {
                let sock = Socket::new(Domain::IPV6, Type::DGRAM, Some(Protocol::UDP)).ok()?;
                sock.set_only_v6(true).ok()?;
                sock
            }
        };
        socket.set_nonblocking(true).ok()?;
        socket.bind(&address.into()).ok()?;
        Some(Self {
            socket: Arc::new(UdpSocket::from_std(std::net::UdpSocket::from(socket)).ok()?),
            mtu,
        })
    }

    async fn send_to(&mut self, buf: &[u8], target: SocketAddr) -> Option<usize> {
        self.socket.send_to(buf, target).await.ok()
    }

    async fn recv_from(&mut self, buf: &mut [u8]) -> Option<(usize, SocketAddr)> {
        self.socket.recv_from(buf).await.ok()
    }

    fn poll_send_to(
        self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
        buf: &[u8],
        target: SocketAddr,
    ) -> Poll<Option<usize>> {
        Poll::Ready(futures::ready!(self.socket.poll_send_to(cx, buf, target)).ok())
    }

    fn poll_recv_from(
        self: Pin<&mut Self>,
        cx: &mut TaskContext<'_>,
        buf: &mut [u8],
    ) -> Poll<Option<(usize, SocketAddr)>> {
        let mut rbuf = ReadBuf::new(buf);
        match futures::ready!(self.socket.poll_recv_from(cx, &mut rbuf)) {
            Ok(from) => Poll::Ready(Some((rbuf.filled().len(), from))),
            Err(_) => Poll::Ready(None),
        }
    }

    fn local_address(&self) -> Option<SocketAddr> {
        self.socket.local_addr().ok()
    }

    fn mtu(&self) -> usize {
        self.mtu
    }
}

pub(crate) struct TokioI2pJoinSet<T>(task::JoinSet<T>, Option<Waker>);

impl<T: Send + 'static> EmissaryJoinSet<T> for TokioI2pJoinSet<T> {
    fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    fn len(&self) -> usize {
        self.0.len()
    }

    fn push<F>(&mut self, future: F)
    where
        F: Future<Output = T> + Send + 'static,
        F::Output: Send,
    {
        let _ = self.0.spawn(future);
        if let Some(waker) = self.1.take() {
            waker.wake_by_ref();
        }
    }
}

impl<T: Send + 'static> Stream for TokioI2pJoinSet<T> {
    type Item = T;

    fn poll_next(mut self: Pin<&mut Self>, cx: &mut TaskContext<'_>) -> Poll<Option<Self::Item>> {
        match self.0.poll_join_next(cx) {
            Poll::Pending | Poll::Ready(None) => {
                self.1 = Some(cx.waker().clone());
                Poll::Pending
            }
            Poll::Ready(Some(Err(_))) => Poll::Ready(None),
            Poll::Ready(Some(Ok(v))) => Poll::Ready(Some(v)),
        }
    }
}

#[derive(Debug, Copy, Clone)]
pub(crate) struct TokioI2pInstant(Instant);

impl EmissaryInstant for TokioI2pInstant {
    fn elapsed(&self) -> Duration {
        self.0.elapsed()
    }
}

#[derive(Clone)]
pub(crate) struct NoopMetric;

impl Counter for NoopMetric {
    fn increment(&mut self, _: usize) {}
    fn increment_with_label(&mut self, _: usize, _: &'static str, _: &'static str) {}
}
impl Gauge for NoopMetric {
    fn increment(&mut self, _: usize) {}
    fn decrement(&mut self, _: usize) {}
}
impl Histogram for NoopMetric {
    fn record(&mut self, _: f64) {}
}
impl MetricsHandle for NoopMetric {
    fn counter(&self, _: &'static str) -> impl Counter {
        NoopMetric
    }
    fn gauge(&self, _: &'static str) -> impl Gauge {
        NoopMetric
    }
    fn histogram(&self, _: &'static str) -> impl Histogram {
        NoopMetric
    }
}

impl EmissaryRuntime for TokioI2pRuntime {
    type TcpStream = TokioI2pTcpStream;
    type UdpSocket = TokioI2pUdpSocket;
    type TcpListener = TokioI2pTcpListener;
    type JoinSet<T: Send + 'static> = TokioI2pJoinSet<T>;
    type MetricsHandle = NoopMetric;
    type Instant = TokioI2pInstant;
    type Timer = Pin<Box<Sleep>>;

    fn spawn<F>(future: F)
    where
        F: Future + Send + 'static,
        F::Output: Send,
    {
        tokio::spawn(future);
    }

    fn time_since_epoch() -> Duration {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
    }

    fn now() -> Self::Instant {
        TokioI2pInstant(Instant::now())
    }

    fn rng() -> impl rand::CryptoRng + rand::RngExt {
        rand::rng()
    }

    fn join_set<T: Send + 'static>() -> Self::JoinSet<T> {
        TokioI2pJoinSet(task::JoinSet::new(), None)
    }

    fn register_metrics(_: Vec<MetricType>, _: Option<u16>) -> Self::MetricsHandle {
        NoopMetric
    }

    fn timer(duration: Duration) -> Self::Timer {
        Box::pin(tokio::time::sleep(duration))
    }

    async fn delay(duration: Duration) {
        tokio::time::sleep(duration).await;
    }

    fn gzip_compress(bytes: impl AsRef<[u8]>) -> Option<Vec<u8>> {
        let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        enc.write_all(bytes.as_ref()).ok()?;
        enc.finish().ok()
    }

    fn gzip_decompress(bytes: impl AsRef<[u8]>) -> Option<Vec<u8>> {
        let mut dec = flate2::write::GzDecoder::new(Vec::new());
        dec.write_all(bytes.as_ref()).ok()?;
        dec.finish().ok()
    }
}

struct NetDbStorage {
    dir: PathBuf,
}

impl EmissaryStorage for NetDbStorage {
    fn save_to_disk(&self, routers: Vec<(String, Option<Vec<u8>>, Profile)>) {
        if std::fs::create_dir_all(&self.dir).is_err() {
            return;
        }
        for (name, router_info, _) in routers {
            let Some(bytes) = router_info else {
                continue;
            };
            if bytes.is_empty() || bytes.len() > MAX_NETDB_INFO_BYTES {
                continue;
            }
            let safe_name: String = name
                .chars()
                .map(|c| {
                    if c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.') {
                        c
                    } else {
                        '_'
                    }
                })
                .collect();
            if safe_name.is_empty() || safe_name.contains("..") {
                continue;
            }
            let path = self.dir.join(format!("routerInfo-{safe_name}.dat"));
            let _ = std::fs::write(path, bytes);
        }
    }
}

// ---------------------------------------------------------------------------
// NetDb disk cache + HTTPS `.su3` reseed fetcher
// ---------------------------------------------------------------------------

fn default_netdb_dir() -> PathBuf {
    crate::profiles::settings_directory(None)
        .map(|d| d.join("i2p-netdb"))
        .unwrap_or_else(|_| std::env::temp_dir().join("modsync-i2p-netdb"))
}

fn load_cached_netdb(dir: &Path) -> Vec<Vec<u8>> {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return Vec::new();
    };
    let now = SystemTime::now();
    let mut out = Vec::new();
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        if !meta.is_file() || meta.len() == 0 || meta.len() > MAX_NETDB_INFO_BYTES as u64 {
            continue;
        }
        if meta
            .modified()
            .ok()
            .and_then(|m| now.duration_since(m).ok())
            .is_some_and(|age| age.as_secs() > NETDB_MAX_AGE_SECS)
        {
            continue;
        }
        if let Ok(bytes) = std::fs::read(&path) {
            out.push(bytes);
        }
    }
    out
}

fn extract_su3_zip(raw: &[u8]) -> Result<Vec<(String, Vec<u8>)>> {
    ensure!(
        raw.len() >= 40 && raw.starts_with(b"I2Psu3"),
        "Invalid I2P SU3 reseed header"
    );
    let version_len = raw[13] as usize;
    let signer_id_len = raw[15] as usize;
    let content_len = u64::from_be_bytes(raw[16..24].try_into()?) as usize;
    let file_kind = raw[25];
    let content_kind = raw[27];
    ensure!(file_kind == 0x00, "Unexpected SU3 file kind {file_kind}");
    ensure!(
        content_kind == 0x03,
        "Unexpected SU3 content kind {content_kind}"
    );
    let start = 40usize
        .checked_add(version_len)
        .and_then(|v| v.checked_add(signer_id_len))
        .context("SU3 header length overflow")?;
    let end = start
        .checked_add(content_len)
        .context("SU3 content length overflow")?;
    ensure!(end <= raw.len(), "Truncated SU3 reseed payload");

    let mut archive = zip::ZipArchive::new(Cursor::new(&raw[start..end]))
        .context("Invalid ZIP inside SU3 reseed")?;
    let mut routers = Vec::new();
    for i in 0..archive.len().min(250) {
        let mut entry = archive.by_index(i)?;
        if !entry.is_file() || entry.size() == 0 || entry.size() > MAX_NETDB_INFO_BYTES as u64 {
            continue;
        }
        let Some(name) = entry.enclosed_name().map(|p| p.to_path_buf()) else {
            continue;
        };
        let Some(fname) = name.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        let mut buf = Vec::with_capacity(entry.size() as usize);
        entry
            .by_ref()
            .take(MAX_NETDB_INFO_BYTES as u64)
            .read_to_end(&mut buf)?;
        routers.push((fname.to_owned(), buf));
    }
    Ok(routers)
}

fn fetch_or_load_netdb(dir: &Path) -> Result<Vec<Vec<u8>>> {
    let cached = load_cached_netdb(dir);
    if cached.len() >= MIN_NETDB_INFOS {
        return Ok(cached);
    }
    let _ = std::fs::create_dir_all(dir);
    let client = reqwest::blocking::Client::builder()
        .use_rustls_tls()
        .no_proxy()
        .user_agent(concat!("ModSync/", env!("CARGO_PKG_VERSION")))
        .timeout(Duration::from_secs(15))
        .build()?;
    let mut order: Vec<usize> = (0..RESEED_URLS.len()).collect();
    let offset = rand::rng().random_range(0..order.len());
    order.rotate_left(offset);

    let mut routers = Vec::new();
    for idx in order {
        let Ok(resp) = client.get(RESEED_URLS[idx]).send() else {
            continue;
        };
        if !resp.status().is_success() {
            continue;
        }
        let mut body = Vec::new();
        if resp.take(MAX_SU3_BYTES).read_to_end(&mut body).is_err() {
            continue;
        }
        if let Ok(parsed) = extract_su3_zip(&body) {
            for (fname, data) in parsed {
                let _ = std::fs::write(dir.join(fname), &data);
                routers.push(data);
            }
            if routers.len() >= MIN_NETDB_INFOS {
                break;
            }
        }
    }
    ensure!(
        !routers.is_empty(),
        "Could not bootstrap I2P NetDb from any reseed server"
    );
    Ok(routers)
}

// ---------------------------------------------------------------------------
// Singleton SAMv3 provider: external `127.0.0.1:7656` (or MODSYNC_I2P_SAM),
// else embedded pure-Rust `emissary-core` router running in the background.
// ---------------------------------------------------------------------------

struct EmbeddedRouterGuard {
    sam_port: u16,
    _thread: std::thread::JoinHandle<()>,
}

static EMBEDDED_ROUTER: OnceLock<Result<EmbeddedRouterGuard, String>> = OnceLock::new();

async fn probe_sam_port(addr: SocketAddr) -> bool {
    let Ok(Ok(mut stream)) =
        tokio::time::timeout(Duration::from_millis(300), TcpStream::connect(addr)).await
    else {
        return false;
    };
    if stream
        .write_all(b"HELLO VERSION MIN=3.1 MAX=3.3\n")
        .await
        .is_err()
    {
        return false;
    }
    let mut reader = BufReader::new(stream);
    let mut line = String::new();
    matches!(
        tokio::time::timeout(Duration::from_millis(500), reader.read_line(&mut line)).await,
        Ok(Ok(n)) if n > 0 && line.contains("RESULT=OK")
    )
}

fn ensure_sam_port(netdb_dir: Option<PathBuf>) -> Result<u16> {
    let startup_secs = env_usize("MODSYNC_I2P_STARTUP_TIMEOUT_SECS", 25, 1, 120) as u64;
    if let Ok(explicit) = std::env::var("MODSYNC_I2P_SAM") {
        let trimmed = explicit.trim();
        if !trimmed.is_empty() && !trimmed.eq_ignore_ascii_case("embedded") {
            let addr: SocketAddr = trimmed
                .parse()
                .with_context(|| format!("Invalid MODSYNC_I2P_SAM address: {trimmed}"))?;
            ensure!(
                addr.ip().is_loopback(),
                "MODSYNC_I2P_SAM must point to loopback"
            );
            let deadline = std::time::Instant::now() + Duration::from_secs(startup_secs);
            let rt = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?;
            while std::time::Instant::now() < deadline {
                if rt.block_on(probe_sam_port(addr)) {
                    return Ok(addr.port());
                }
                std::thread::sleep(Duration::from_millis(200));
            }
            bail!("Timed out waiting for external SAMv3 bridge on {addr}");
        }
    }

    let guard = EMBEDDED_ROUTER.get_or_init(|| {
        let dir = netdb_dir.unwrap_or_else(default_netdb_dir);
        let routers = fetch_or_load_netdb(&dir).map_err(|e| format!("{e:#}"))?;
        let (tx, rx) = std::sync::mpsc::sync_channel::<Result<u16, String>>(1);
        let handle = std::thread::Builder::new()
            .name("modsync-i2p-router".to_owned())
            .spawn(move || {
                let Ok(rt) = tokio::runtime::Builder::new_multi_thread()
                    .worker_threads(4)
                    .enable_all()
                    .build()
                else {
                    let _ = tx.send(Err("Failed to start I2P Tokio runtime".to_owned()));
                    return;
                };
                rt.block_on(async move {
                    let mut iv = [0u8; 16];
                    let mut ntcp_key = [0u8; 32];
                    let mut rng = rand::rng();
                    rng.fill(&mut iv);
                    rng.fill(&mut ntcp_key);

                    // Client-only outbound NTCP2 mode (`publish: false`, `ssu2: None`):
                    // dials public I2P routers outbound over TCP without binding any `0.0.0.0` listener.
                    let config = Config {
                        bandwidth: Some(BandwidthConfig {
                            bandwidth: 64 * 1024 * 1024,
                            share_ratio: 0.0,
                        }),
                        exploratory: Some(ExploratoryConfig {
                            inbound_len: Some(1),
                            inbound_count: Some(8),
                            outbound_len: Some(1),
                            outbound_count: Some(8),
                        }),
                        ntcp2: Some(Ntcp2Config {
                            ipv4: true,
                            ipv4_host: None,
                            ipv6: false,
                            ipv6_host: None,
                            iv,
                            key: ntcp_key,
                            port: 0,
                            publish: false,
                            ml_kem: None,
                            disable_pq: false,
                        }),
                        ssu2: None,
                        routers,
                        samv3_config: Some(SamConfig {
                            tcp_port: 0,
                            udp_port: 0,
                            host: "127.0.0.1".to_owned(),
                        }),
                        transit: Some(TransitConfig {
                            max_tunnels: Some(0),
                        }),
                        refresh_interval: Some(1),
                        ..Default::default()
                    };
                    match Router::<TokioI2pRuntime>::new(
                        config,
                        None,
                        Some(Arc::new(NetDbStorage { dir })),
                    )
                    .await
                    {
                        Ok((router, _events, _ri)) => {
                            let port = router
                                .protocol_address_info()
                                .sam_tcp
                                .map(|a| a.port())
                                .ok_or_else(|| "Embedded router did not bind SAMv3".to_owned());
                            let is_ok = port.is_ok();
                            let _ = tx.send(port);
                            if is_ok {
                                router.await;
                            }
                        }
                        Err(error) => {
                            let _ = tx.send(Err(format!("Embedded I2P router failed: {error:?}")));
                        }
                    }
                });
            })
            .map_err(|e| format!("Failed to spawn I2P router thread: {e}"))?;
        let sam_port = rx
            .recv()
            .map_err(|_| "Embedded I2P router exited before reporting SAM port".to_owned())??;
        Ok(EmbeddedRouterGuard {
            sam_port,
            _thread: handle,
        })
    });
    match guard {
        Ok(g) => Ok(g.sam_port),
        Err(msg) => bail!("{msg}"),
    }
}

// ---------------------------------------------------------------------------
// I2P destination/b32 math & bencode helper
// ---------------------------------------------------------------------------

fn i2p_b64_to_b32(dest_b64: &str) -> Option<String> {
    let trimmed = dest_b64.trim().trim_end_matches(".i2p");
    if trimmed.to_ascii_lowercase().ends_with(".b32") {
        let host = trimmed.to_ascii_lowercase();
        return Some(format!("{host}.i2p"));
    }
    let decoded = base64_decode_i2p(trimmed)?;
    if decoded.len() < 387 {
        return None;
    }
    let cert_len = u16::from_be_bytes([decoded[385], decoded[386]]) as usize;
    let dest_end = 387usize.checked_add(cert_len)?;
    let dest_bytes = decoded.get(..dest_end)?;
    let hash: [u8; 32] = Sha256::digest(dest_bytes).into();
    Some(format!("{}.b32.i2p", base32_encode(hash)))
}

fn base64_decode_i2p(text: &str) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(text.len() * 3 / 4);
    let mut buffer = 0u32;
    let mut bits = 0u8;
    for byte in text.bytes() {
        let val = match byte {
            b'A'..=b'Z' => byte - b'A',
            b'a'..=b'z' => byte - b'a' + 26,
            b'0'..=b'9' => byte - b'0' + 52,
            b'-' | b'+' => 62,
            b'~' | b'/' => 63,
            b'=' | b' ' | b'\r' | b'\n' => continue,
            _ => return None,
        };
        buffer = (buffer << 6) | u32::from(val);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((buffer >> bits) as u8);
        }
    }
    Some(out)
}

#[derive(Debug, Clone)]
enum Bencode {
    Int(i64),
    Bytes(Vec<u8>),
    List(Vec<Bencode>),
    Dict(BTreeMap<Vec<u8>, Bencode>),
}

impl Bencode {
    fn parse(input: &[u8]) -> Result<(Self, &[u8])> {
        let first = *input.first().context("Unexpected end of bencode")?;
        match first {
            b'i' => {
                let end = input
                    .iter()
                    .position(|&b| b == b'e')
                    .context("Unterminated bencode int")?;
                let num: i64 = std::str::from_utf8(&input[1..end])?.parse()?;
                Ok((Self::Int(num), &input[end + 1..]))
            }
            b'l' => {
                let mut rest = &input[1..];
                let mut items = Vec::new();
                while !rest.starts_with(b"e") {
                    let (item, next) = Self::parse(rest)?;
                    items.push(item);
                    rest = next;
                }
                Ok((Self::List(items), &rest[1..]))
            }
            b'd' => {
                let mut rest = &input[1..];
                let mut map = BTreeMap::new();
                while !rest.starts_with(b"e") {
                    let (key, next) = Self::parse(rest)?;
                    let Self::Bytes(key_bytes) = key else {
                        bail!("Bencode dict key must be bytes");
                    };
                    let (val, next2) = Self::parse(next)?;
                    map.insert(key_bytes, val);
                    rest = next2;
                }
                Ok((Self::Dict(map), &rest[1..]))
            }
            b'0'..=b'9' => {
                let colon = input
                    .iter()
                    .position(|&b| b == b':')
                    .context("Missing bencode string colon")?;
                let len: usize = std::str::from_utf8(&input[..colon])?.parse()?;
                let body = &input[colon + 1..];
                ensure!(body.len() >= len, "Truncated bencode string");
                Ok((Self::Bytes(body[..len].to_vec()), &body[len..]))
            }
            other => bail!("Invalid bencode prefix byte {other}"),
        }
    }

    fn encode(&self, out: &mut Vec<u8>) {
        match self {
            Self::Int(v) => {
                out.push(b'i');
                out.extend_from_slice(v.to_string().as_bytes());
                out.push(b'e');
            }
            Self::Bytes(b) => {
                out.extend_from_slice(b.len().to_string().as_bytes());
                out.push(b':');
                out.extend_from_slice(b);
            }
            Self::List(items) => {
                out.push(b'l');
                for item in items {
                    item.encode(out);
                }
                out.push(b'e');
            }
            Self::Dict(map) => {
                out.push(b'd');
                for (k, v) in map {
                    out.extend_from_slice(k.len().to_string().as_bytes());
                    out.push(b':');
                    out.extend_from_slice(k);
                    v.encode(out);
                }
                out.push(b'e');
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Virtual peer address map (`198.18.0.1`..`198.19.255.254` <-> `.b32.i2p`)
// ---------------------------------------------------------------------------

struct PeerMap {
    ip_to_b32: HashMap<Ipv4Addr, String>,
    b32_to_ip: HashMap<String, Ipv4Addr>,
    next_id: u32,
}

impl PeerMap {
    fn new() -> Self {
        Self {
            ip_to_b32: HashMap::new(),
            b32_to_ip: HashMap::new(),
            next_id: 1,
        }
    }

    fn insert_or_get(&mut self, b32_host: &str) -> Ipv4Addr {
        let key = b32_host.trim().to_ascii_lowercase();
        if let Some(&existing) = self.b32_to_ip.get(&key) {
            return existing;
        }
        // RFC 2544 benchmarking block 198.18.0.0/15 (131,070 slots) stays strictly
        // internal and non-routable on clearnet while passing librqbit IPv4 checks.
        let slot = (self.next_id % 131_070).max(1);
        self.next_id = self.next_id.wrapping_add(1);
        let octets = (0xC612_0000u32 + slot).to_be_bytes();
        let ip = Ipv4Addr::new(octets[0], octets[1], octets[2], octets[3]);
        self.ip_to_b32.insert(ip, key.clone());
        self.b32_to_ip.insert(key, ip);
        ip
    }

    fn lookup_b32(&self, ip: Ipv4Addr) -> Option<String> {
        self.ip_to_b32.get(&ip).cloned()
    }
}

// ---------------------------------------------------------------------------
// Concurrent lock-free SAMv3 stream connect
// ---------------------------------------------------------------------------

async fn read_sam_line(reader: &mut BufReader<TcpStream>) -> Result<String> {
    let mut line = String::new();
    let n = reader.read_line(&mut line).await?;
    ensure!(n > 0, "SAMv3 bridge closed unexpectedly");
    Ok(line)
}

async fn sam_generate_destination(sam_port: u16) -> Result<(String, String)> {
    let mut stream = TcpStream::connect(("127.0.0.1", sam_port)).await?;
    let _ = stream.set_nodelay(true);
    stream.write_all(b"HELLO VERSION MIN=3.1 MAX=3.3\n").await?;
    let mut reader = BufReader::new(stream);
    let hello_reply = read_sam_line(&mut reader).await?;
    ensure!(
        hello_reply.contains("RESULT=OK"),
        "SAM HELLO failed: {}",
        hello_reply.trim()
    );
    reader
        .get_mut()
        .write_all(b"DEST GENERATE SIGNATURE_TYPE=7\n")
        .await?;
    let dest_reply = read_sam_line(&mut reader).await?;
    ensure!(
        dest_reply.starts_with("DEST REPLY"),
        "SAM DEST GENERATE failed: {}",
        dest_reply.trim()
    );
    let mut pub_b64 = None;
    let mut priv_b64 = None;
    for tok in dest_reply.split_whitespace() {
        if let Some(val) = tok.strip_prefix("PUB=") {
            pub_b64 = Some(val.to_owned());
        } else if let Some(val) = tok.strip_prefix("PRIV=") {
            priv_b64 = Some(val.to_owned());
        }
    }
    let pub_key = pub_b64
        .filter(|s| !s.is_empty())
        .context("SAM DEST REPLY missing PUB")?;
    let priv_key = priv_b64
        .filter(|s| !s.is_empty())
        .context("SAM DEST REPLY missing PRIV")?;
    Ok((pub_key, priv_key))
}

async fn sam_stream_connect(sam_port: u16, session_id: &str, target: &str) -> Result<TcpStream> {
    let mut stream = TcpStream::connect(("127.0.0.1", sam_port)).await?;
    let _ = stream.set_nodelay(true);
    stream.write_all(b"HELLO VERSION MIN=3.1 MAX=3.3\n").await?;
    let mut reader = BufReader::new(stream);
    let hello_reply = read_sam_line(&mut reader).await?;
    ensure!(
        hello_reply.contains("RESULT=OK"),
        "SAM HELLO failed: {}",
        hello_reply.trim()
    );
    let cmd = format!("STREAM CONNECT ID={session_id} DESTINATION={target} SILENT=false\n");
    reader.get_mut().write_all(cmd.as_bytes()).await?;
    let connect_reply = read_sam_line(&mut reader).await?;
    ensure!(
        connect_reply.contains("RESULT=OK"),
        "SAM STREAM CONNECT to {target} failed: {}",
        connect_reply.trim()
    );
    ensure!(
        reader.buffer().is_empty(),
        "Unexpected buffered SAM payload after connect"
    );
    Ok(reader.into_inner())
}

// ---------------------------------------------------------------------------
// Firewalling Local SOCKS5 Server & HTTP OpenTracker Translator Bridge
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct RemoteTracker {
    host: String,
    path: String,
    semaphore: Arc<tokio::sync::Semaphore>,
    cooldown_until: Arc<AtomicU64>,
}

fn now_epoch_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn parse_tracker_urls() -> Vec<RemoteTracker> {
    let raw = std::env::var("MODSYNC_I2P_TRACKERS").ok();
    let list: Vec<String> = match raw {
        Some(v) if !v.trim().is_empty() => v
            .split([',', '\n'])
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .collect(),
        _ => DEFAULT_I2P_TRACKERS
            .iter()
            .map(|s| (*s).to_owned())
            .collect(),
    };
    list.into_iter()
        .filter_map(|u| {
            let parsed = reqwest::Url::parse(&u).ok()?;
            let host = parsed.host_str()?.to_owned();
            let path = if parsed.path().is_empty() {
                "/a".to_owned()
            } else {
                parsed.path().to_owned()
            };
            Some(RemoteTracker {
                host,
                path,
                semaphore: Arc::new(tokio::sync::Semaphore::new(16)),
                cooldown_until: Arc::new(AtomicU64::new(0)),
            })
        })
        .collect()
}

fn env_usize(name: &str, default: usize, min: usize, max: usize) -> usize {
    std::env::var(name)
        .ok()
        .and_then(|v| v.trim().parse::<usize>().ok())
        .unwrap_or(default)
        .clamp(min, max)
}

/// Active I2P overlay bridge keeping a SAMv3 session, inbound forwarder, firewalling
/// SOCKS5 proxy, and HTTP OpenTracker translator alive.
pub struct I2pLoopbackBridge {
    sam_port: u16,
    socks_port: u16,
    local_trackers: Vec<String>,
    _session: Arc<AsyncMutex<SamSession<style::Stream>>>,
    _socks_task: tokio::task::JoinHandle<()>,
    _tracker_task: tokio::task::JoinHandle<()>,
}

impl I2pLoopbackBridge {
    /// Start or attach to an I2P SAMv3 router, create a high-throughput Stream session,
    /// and launch the loopback SOCKS5 + HTTP tracker bridges within a bounded startup budget.
    pub async fn start(cache_dir: Option<PathBuf>) -> Result<Self> {
        let startup_secs = env_usize("MODSYNC_I2P_STARTUP_TIMEOUT_SECS", 25, 1, 120) as u64;
        tokio::time::timeout(
            Duration::from_secs(startup_secs),
            Self::start_inner(cache_dir, startup_secs),
        )
        .await
        .with_context(|| format!("I2P overlay bootstrap exceeded {startup_secs}s"))?
    }

    async fn start_inner(cache_dir: Option<PathBuf>, startup_secs: u64) -> Result<Self> {
        let dir = cache_dir.clone();
        let sam_port = tokio::task::spawn_blocking(move || ensure_sam_port(dir))
            .await
            .context("I2P startup task panicked")??;

        let hops = env_usize("MODSYNC_I2P_HOPS", 1, 1, 3);
        let tunnels = env_usize("MODSYNC_I2P_TUNNELS", 16, 2, 32);
        let (own_dest_b64, priv_key) = sam_generate_destination(sam_port).await?;
        let opts = SessionOptions {
            samv3_tcp_port: sam_port,
            destination: DestinationKind::Persistent {
                private_key: priv_key,
            },
            lease_set_enc_type: Some("4,0".to_owned()),
            silent_forward: true,
            inbound_len: hops,
            outbound_len: hops,
            inbound_quantity: tunnels,
            outbound_quantity: tunnels,
            ..Default::default()
        };
        let session_id = opts.nickname.clone();

        let session = tokio::time::timeout(
            Duration::from_secs(startup_secs),
            SamSession::<style::Stream>::new(opts),
        )
        .await
        .context("Timed out waiting for I2P tunnels")??;

        let own_b32 = i2p_b64_to_b32(&own_dest_b64)
            .context("Failed to compute local I2P .b32 destination")?;

        let peer_map = Arc::new(RwLock::new(PeerMap::new()));
        let remote_trackers = parse_tracker_urls();

        let trk_listener = TcpListener::bind(("127.0.0.1", 0u16)).await?;
        let trk_port = trk_listener.local_addr()?.port();
        let socks_listener = TcpListener::bind(("127.0.0.1", 0u16)).await?;
        let socks_port = socks_listener.local_addr()?.port();

        let local_trackers: Vec<String> = (0..remote_trackers.len())
            .map(|i| format!("http://127.0.0.1:{trk_port}/announce/{i}"))
            .collect();

        let trk_peer_map = peer_map.clone();
        let trk_sid = session_id.clone();
        let trk_own_b64 = own_dest_b64.clone();
        let trk_own_b32 = own_b32.clone();
        let _tracker_task = tokio::spawn(async move {
            run_tracker_bridge(
                trk_listener,
                sam_port,
                trk_sid,
                trk_own_b64,
                trk_own_b32,
                remote_trackers,
                trk_peer_map,
            )
            .await;
        });

        let socks_sid = session_id.clone();
        let _socks_task = tokio::spawn(async move {
            run_firewalling_socks5(socks_listener, trk_port, sam_port, socks_sid, peer_map).await;
        });

        Ok(Self {
            sam_port,
            socks_port,
            local_trackers,
            _session: Arc::new(AsyncMutex::new(session)),
            _socks_task,
            _tracker_task,
        })
    }

    /// Instruct the I2P session to forward all inbound streams directly to `librqbit`'s listener.
    pub async fn forward_to(&self, bt_listen_port: u16) -> Result<()> {
        self._session
            .lock()
            .await
            .forward(bt_listen_port)
            .await
            .with_context(|| format!("SAM STREAM FORWARD failed (sam={})", self.sam_port))?;
        Ok(())
    }

    pub fn socks_url(&self) -> String {
        format!("socks5://127.0.0.1:{}", self.socks_port)
    }

    pub fn local_trackers(&self) -> &[String] {
        &self.local_trackers
    }
}

impl Drop for I2pLoopbackBridge {
    fn drop(&mut self) {
        self._socks_task.abort();
        self._tracker_task.abort();
    }
}

async fn run_firewalling_socks5(
    listener: TcpListener,
    allowed_tracker_port: u16,
    sam_port: u16,
    session_id: String,
    peer_map: Arc<RwLock<PeerMap>>,
) {
    while let Ok((stream, _)) = listener.accept().await {
        let peer_map = peer_map.clone();
        let sid = session_id.clone();
        tokio::spawn(async move {
            let _ =
                handle_socks5_conn(stream, allowed_tracker_port, sam_port, &sid, &peer_map).await;
        });
    }
}

async fn handle_socks5_conn(
    mut client: TcpStream,
    allowed_tracker_port: u16,
    sam_port: u16,
    session_id: &str,
    peer_map: &RwLock<PeerMap>,
) -> Result<()> {
    let mut greeting = [0u8; 2];
    client.read_exact(&mut greeting).await?;
    ensure!(greeting[0] == 5, "Expected SOCKS5 greeting");
    let mut methods = vec![0u8; greeting[1] as usize];
    client.read_exact(&mut methods).await?;
    if !methods.contains(&0) {
        let _ = client.write_all(&[5, 0xff]).await;
        bail!("Only no-auth SOCKS5 is supported");
    }
    client.write_all(&[5, 0]).await?;

    let mut head = [0u8; 4];
    client.read_exact(&mut head).await?;
    if head[0] != 5 || head[1] != 1 {
        let _ = client.write_all(&[5, 7, 0, 1, 0, 0, 0, 0, 0, 0]).await;
        bail!("Unsupported SOCKS5 command");
    }
    let upstream = match head[3] {
        1 => {
            let mut addr = [0u8; 4];
            client.read_exact(&mut addr).await?;
            let mut port_bytes = [0u8; 2];
            client.read_exact(&mut port_bytes).await?;
            let port = u16::from_be_bytes(port_bytes);
            let ip = Ipv4Addr::from(addr);
            let mapped_b32 = if ip == Ipv4Addr::LOCALHOST && port == allowed_tracker_port {
                None
            } else {
                Some(peer_map.read().unwrap().lookup_b32(ip))
            };
            match mapped_b32 {
                None => TcpStream::connect((ip, port)).await?,
                Some(Some(b32)) => {
                    match tokio::time::timeout(
                        Duration::from_secs(60),
                        sam_stream_connect(sam_port, session_id, &b32),
                    )
                    .await
                    {
                        Ok(Ok(stream)) => stream,
                        _ => {
                            let _ = client.write_all(&[5, 4, 0, 1, 0, 0, 0, 0, 0, 0]).await;
                            bail!("I2P peer unreachable: {b32}");
                        }
                    }
                }
                Some(None) => {
                    let _ = client.write_all(&[5, 2, 0, 1, 0, 0, 0, 0, 0, 0]).await;
                    bail!("Blocked non-I2P clearnet peer {ip}:{port}");
                }
            }
        }
        3 => {
            let len = client.read_u8().await? as usize;
            let mut domain = vec![0u8; len];
            client.read_exact(&mut domain).await?;
            let mut port_bytes = [0u8; 2];
            client.read_exact(&mut port_bytes).await?;
            let _ = client.write_all(&[5, 2, 0, 1, 0, 0, 0, 0, 0, 0]).await;
            bail!("Blocked domain target {}", String::from_utf8_lossy(&domain));
        }
        4 => {
            let mut addr = [0u8; 16];
            client.read_exact(&mut addr).await?;
            let mut port_bytes = [0u8; 2];
            client.read_exact(&mut port_bytes).await?;
            let _ = client.write_all(&[5, 2, 0, 1, 0, 0, 0, 0, 0, 0]).await;
            bail!("Blocked IPv6 clearnet target");
        }
        _ => {
            let _ = client.write_all(&[5, 8, 0, 1, 0, 0, 0, 0, 0, 0]).await;
            bail!("Unknown SOCKS5 address type");
        }
    };

    client.write_all(&[5, 0, 0, 1, 0, 0, 0, 0, 0, 0]).await?;
    let (mut cr, mut cw) = client.into_split();
    let (mut ur, mut uw) = upstream.into_split();
    let c2u = tokio::io::copy(&mut cr, &mut uw);
    let u2c = tokio::io::copy(&mut ur, &mut cw);
    let _ = tokio::join!(c2u, u2c);
    Ok(())
}

async fn run_tracker_bridge(
    listener: TcpListener,
    sam_port: u16,
    session_id: String,
    own_dest_b64: String,
    own_b32: String,
    trackers: Vec<RemoteTracker>,
    peer_map: Arc<RwLock<PeerMap>>,
) {
    let trackers = Arc::new(trackers);
    while let Ok((stream, _)) = listener.accept().await {
        let trackers = trackers.clone();
        let peer_map = peer_map.clone();
        let sid = session_id.clone();
        let b64 = own_dest_b64.clone();
        let b32 = own_b32.clone();
        tokio::spawn(async move {
            let _ =
                handle_tracker_http(stream, sam_port, &sid, &b64, &b32, &trackers, &peer_map).await;
        });
    }
}

async fn handle_tracker_http(
    mut client: TcpStream,
    sam_port: u16,
    session_id: &str,
    own_dest_b64: &str,
    own_b32: &str,
    trackers: &[RemoteTracker],
    peer_map: &RwLock<PeerMap>,
) -> Result<()> {
    let mut req_buf = Vec::with_capacity(2048);
    let mut chunk = [0u8; 1024];
    loop {
        let n = tokio::time::timeout(Duration::from_secs(5), client.read(&mut chunk)).await??;
        if n == 0 {
            bail!("EOF before tracker HTTP request");
        }
        req_buf.extend_from_slice(&chunk[..n]);
        if req_buf.windows(4).any(|w| w == b"\r\n\r\n") || req_buf.len() >= 16 * 1024 {
            break;
        }
    }
    let req_text = std::str::from_utf8(&req_buf)?;
    let first_line = req_text.lines().next().unwrap_or("");
    let path_and_query = first_line.split_whitespace().nth(1).unwrap_or("");
    let (path, raw_query) = path_and_query
        .split_once('?')
        .unwrap_or((path_and_query, ""));
    let idx: usize = path
        .strip_prefix("/announce/")
        .and_then(|s| s.parse().ok())
        .context("Invalid tracker index")?;
    let tracker = trackers.get(idx).context("Unknown tracker index")?;

    let filtered_query: Vec<&str> = raw_query
        .split('&')
        .filter(|pair| {
            let key = pair.split('=').next().unwrap_or("");
            !key.is_empty()
                && !key.eq_ignore_ascii_case("ip")
                && !key.eq_ignore_ascii_case("compact")
                && !key.eq_ignore_ascii_case("port")
        })
        .collect();
    let encoded_dest = own_dest_b64.replace('=', "%3D");
    let query_sep = if filtered_query.is_empty() { "" } else { "&" };
    let full_target = format!(
        "{}?{}{query_sep}port=6881&compact=1&ip={encoded_dest}.i2p",
        tracker.path,
        filtered_query.join("&")
    );

    let now = now_epoch_secs();
    let result = if now < tracker.cooldown_until.load(Ordering::Relaxed) {
        Err(anyhow::anyhow!(
            "I2P tracker {} circuit-broken in cooldown",
            tracker.host
        ))
    } else if let Ok(_permit) = tracker.semaphore.acquire().await {
        let res = query_i2p_tracker(
            sam_port,
            session_id,
            &tracker.host,
            &full_target,
            own_b32,
            peer_map,
        )
        .await;
        if res.is_err() {
            tracker
                .cooldown_until
                .store(now_epoch_secs().saturating_add(120), Ordering::Relaxed);
        }
        res
    } else {
        bail!("I2P tracker semaphore closed");
    };

    let body = match result {
        Ok(bencoded) => bencoded,
        Err(error) => {
            let msg = format!("I2P tracker unavailable: {error:#}");
            let mut fail = BTreeMap::new();
            fail.insert(b"failure reason".to_vec(), Bencode::Bytes(msg.into_bytes()));
            let mut out = Vec::new();
            Bencode::Dict(fail).encode(&mut out);
            out
        }
    };
    let header = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    client.write_all(header.as_bytes()).await?;
    client.write_all(&body).await?;
    Ok(())
}

fn parse_content_length(headers: &[u8]) -> Option<usize> {
    let text = std::str::from_utf8(headers).ok()?;
    for line in text.lines() {
        if let Some((name, val)) = line.split_once(':')
            && name.trim().eq_ignore_ascii_case("content-length")
            && let Ok(len) = val.trim().parse::<usize>()
        {
            return Some(len);
        }
    }
    None
}

async fn query_i2p_tracker(
    sam_port: u16,
    session_id: &str,
    tracker_host: &str,
    path_and_query: &str,
    own_b32: &str,
    peer_map: &RwLock<PeerMap>,
) -> Result<Vec<u8>> {
    let mut remote = tokio::time::timeout(
        Duration::from_secs(15),
        sam_stream_connect(sam_port, session_id, tracker_host),
    )
    .await
    .context("Timed out connecting to I2P tracker")??;

    let req = format!(
        "GET {path_and_query} HTTP/1.0\r\nHost: {tracker_host}\r\nUser-Agent: ModSync/{}\r\nAccept: */*\r\nConnection: close\r\n\r\n",
        env!("CARGO_PKG_VERSION")
    );
    remote.write_all(req.as_bytes()).await?;

    let mut raw = Vec::new();
    let deadline = tokio::time::Instant::now() + Duration::from_secs(15);
    let mut buf = [0u8; 4096];
    let mut expected_total: Option<usize> = None;
    loop {
        let left = deadline.saturating_duration_since(tokio::time::Instant::now());
        if left.is_zero() {
            bail!("Timed out reading I2P tracker reply");
        }
        let n = tokio::time::timeout(left, remote.read(&mut buf)).await??;
        if n == 0 {
            break;
        }
        raw.extend_from_slice(&buf[..n]);
        ensure!(
            raw.len() <= MAX_TRACKER_BODY_BYTES,
            "Tracker reply too large"
        );
        if expected_total.is_none()
            && let Some(hdr_end) = raw.windows(4).position(|w| w == b"\r\n\r\n")
            && let Some(content_len) = parse_content_length(&raw[..hdr_end])
        {
            let total = hdr_end.saturating_add(4).saturating_add(content_len);
            ensure!(total <= MAX_TRACKER_BODY_BYTES, "Tracker reply too large");
            expected_total = Some(total);
        }
        if let Some(total) = expected_total
            && raw.len() >= total
        {
            break;
        }
    }

    let hdr_end = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .context("Missing HTTP headers in I2P tracker reply")?;
    if let Ok(hdr_str) = std::str::from_utf8(&raw[..hdr_end])
        && let Some(status_line) = hdr_str.lines().next()
        && let Some(code) = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse::<u16>().ok())
    {
        ensure!(
            (200..300).contains(&code),
            "I2P tracker returned HTTP {code}"
        );
    }
    let body = &raw[hdr_end + 4..];
    let (parsed, _) = Bencode::parse(body)?;
    let Bencode::Dict(mut dict) = parsed else {
        bail!("Tracker reply must be a bencoded dictionary");
    };
    if dict.contains_key(b"failure reason".as_slice()) {
        let mut out = Vec::new();
        Bencode::Dict(dict).encode(&mut out);
        return Ok(out);
    }

    let mut peer_ips = HashSet::new();
    let mut compact = Vec::new();
    let mut add_b32_peer = |b32: &str, port: u16| {
        if b32.eq_ignore_ascii_case(own_b32) {
            return;
        }
        let v_ip = peer_map.write().unwrap().insert_or_get(b32);
        if peer_ips.insert(v_ip) {
            compact.extend_from_slice(&v_ip.octets());
            compact.extend_from_slice(&port.max(1).to_be_bytes());
        }
    };

    if let Some(peers_val) = dict.remove(b"peers".as_slice()) {
        match peers_val {
            Bencode::Bytes(raw_peers) if raw_peers.len() % 32 == 0 => {
                for chunk in raw_peers.chunks_exact(32) {
                    let b32 = format!("{}.b32.i2p", base32_encode(chunk));
                    add_b32_peer(&b32, 6881);
                }
            }
            Bencode::List(items) => {
                for item in items {
                    let Bencode::Dict(mut pd) = item else {
                        continue;
                    };
                    let port = match pd.get(b"port".as_slice()) {
                        Some(Bencode::Int(p)) if *p > 0 && *p <= u16::MAX as i64 => *p as u16,
                        _ => 6881,
                    };
                    if let Some(Bencode::Bytes(ip_bytes)) = pd.remove(b"ip".as_slice())
                        && let Ok(ip_str) = std::str::from_utf8(&ip_bytes)
                        && let Some(b32) = i2p_b64_to_b32(ip_str)
                    {
                        add_b32_peer(&b32, port);
                    }
                }
            }
            _ => {}
        }
    }

    dict.insert(b"peers".to_vec(), Bencode::Bytes(compact));
    if let Some(Bencode::Int(interval)) = dict.get_mut(b"interval".as_slice())
        && *interval > 60
    {
        *interval = 60;
    }
    if let Some(Bencode::Int(min_interval)) = dict.get_mut(b"min interval".as_slice())
        && *min_interval > 30
    {
        *min_interval = 30;
    }
    let mut out = Vec::new();
    Bencode::Dict(dict).encode(&mut out);
    Ok(out)
}
