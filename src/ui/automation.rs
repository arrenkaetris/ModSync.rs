//! Opt-in local automation bridge (`--automation-socket`) for headless semantic UI driving.
//!
//! Disabled unless `--automation-socket` is explicitly supplied at launch. When enabled,
//! exposes rendered page/modal/control snapshots over a `0o600` Unix domain socket (or
//! `127.0.0.1` loopback TCP on non-Unix) and dispatches commands (`scroll_into_view`,
//! `click`, `set_text`, `key`) through `egui`'s real `RawInput` / AccessKit pipeline.
use anyhow::{Context, Result, bail, ensure};
use eframe::egui;
use serde::{Deserialize, Serialize};
use std::{
    cell::RefCell,
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, Sender},
    },
    thread::JoinHandle,
};

static ACTIVE: AtomicBool = AtomicBool::new(false);

#[derive(Clone)]
pub(super) struct ControlRecord {
    pub id: String,
    pub egui_id: egui::Id,
    pub label: String,
    pub enabled: bool,
    pub checked: Option<bool>,
    pub rect: egui::Rect,
    pub modal: Option<String>,
}

#[derive(Default)]
struct ThreadCapture {
    capturing: bool,
    modal_stack: Vec<String>,
    modals: Vec<String>,
    controls: Vec<ControlRecord>,
}

thread_local! {
    static CAPTURE: RefCell<ThreadCapture> = RefCell::new(ThreadCapture::default());
}

pub(super) fn begin_frame() {
    if !ACTIVE.load(Ordering::Relaxed) {
        return;
    }
    CAPTURE.with(|cell| {
        let mut capture = cell.borrow_mut();
        capture.capturing = true;
        capture.modal_stack.clear();
        capture.modals.clear();
        capture.controls.clear();
    });
}

pub(crate) fn with_modal<R>(name: &str, f: impl FnOnce() -> R) -> R {
    if !ACTIVE.load(Ordering::Relaxed) {
        return f();
    }
    CAPTURE.with(|cell| {
        let mut capture = cell.borrow_mut();
        if capture.capturing {
            let owned = name.to_owned();
            if !capture.modals.contains(&owned) {
                capture.modals.push(owned.clone());
            }
            capture.modal_stack.push(owned);
        }
    });
    let out = f();
    CAPTURE.with(|cell| {
        let mut capture = cell.borrow_mut();
        if capture.capturing {
            capture.modal_stack.pop();
        }
    });
    out
}

fn record_widget(
    response: &egui::Response,
    id: &str,
    label: &str,
    checked: Option<bool>,
    widget_type: egui::WidgetType,
) {
    if !ACTIVE.load(Ordering::Relaxed) {
        return;
    }
    let enabled = response.enabled();
    let info_label = label.to_owned();
    if let Some(checked) = checked {
        response.widget_info(move || {
            egui::WidgetInfo::selected(widget_type, enabled, checked, info_label.as_str())
        });
    } else {
        response.widget_info(move || {
            egui::WidgetInfo::labeled(widget_type, enabled, info_label.as_str())
        });
    }
    CAPTURE.with(|cell| {
        let mut capture = cell.borrow_mut();
        if !capture.capturing {
            return;
        }
        let modal = capture.modal_stack.last().cloned();
        if let Some(existing) = capture.controls.iter_mut().find(|c| c.id == id) {
            *existing = ControlRecord {
                id: id.to_owned(),
                egui_id: response.id,
                label: label.to_owned(),
                enabled,
                checked,
                rect: response.rect,
                modal,
            };
        } else {
            capture.controls.push(ControlRecord {
                id: id.to_owned(),
                egui_id: response.id,
                label: label.to_owned(),
                enabled,
                checked,
                rect: response.rect,
                modal,
            });
        }
    });
}

pub(crate) trait ResponseExt {
    fn auto_id(self, id: &str, label: &str) -> Self;
    fn auto_check(self, id: &str, label: &str, checked: bool) -> Self;
    fn auto_text(self, id: &str, label: &str) -> Self;
}

impl ResponseExt for egui::Response {
    #[inline]
    fn auto_id(self, id: &str, label: &str) -> Self {
        record_widget(&self, id, label, None, egui::WidgetType::Button);
        self
    }

    #[inline]
    fn auto_check(self, id: &str, label: &str, checked: bool) -> Self {
        record_widget(&self, id, label, Some(checked), egui::WidgetType::Checkbox);
        self
    }

    #[inline]
    fn auto_text(self, id: &str, label: &str) -> Self {
        record_widget(&self, id, label, None, egui::WidgetType::TextEdit);
        self
    }
}

#[derive(Clone, Default, Serialize)]
pub(super) struct DownloadsStatsSnapshot {
    pub status: String,
    pub source_stats: Option<String>,
    pub active: bool,
    pub mirror_active: usize,
    pub mirror_peers: usize,
    pub mirror_bps: u64,
    pub mirror_done: usize,
    pub mirror_fallback: usize,
    pub mirror_bytes: u64,
    pub host_active: usize,
    pub host_bps: u64,
    pub host_done: usize,
    pub host_fallback: usize,
    pub host_bytes: u64,
    pub local_ready: usize,
}

#[derive(Clone, Serialize)]
pub(super) struct ControlSnapshot {
    pub id: String,
    pub label: String,
    pub enabled: bool,
    pub checked: Option<bool>,
    pub rect: [f32; 4],
}

#[derive(Clone, Serialize)]
pub(super) struct Snapshot {
    pub frame: u64,
    pub wizard_page: Option<String>,
    pub utility: bool,
    pub page: usize,
    pub modals: Vec<String>,
    pub controls: Vec<ControlSnapshot>,
    pub downloads_stats: DownloadsStatsSnapshot,
    pub validated: bool,
    pub validation_passed: Option<bool>,
    pub validation_active: bool,
    pub validation_status: String,
    pub completed_base: Option<Vec<String>>,
    pub finished: bool,
    pub phase_failed: bool,
    pub installing_active: bool,
    pub installing_failed: bool,
    pub busy: bool,
    pub sharing_edit_blocked: bool,
    pub selection_summary: Option<String>,
    pub selected_base: usize,
    pub selected_widescreen: usize,
    pub recent_logs: Vec<String>,
}

pub(super) struct AppStateSnapshot {
    pub wizard_page: Option<String>,
    pub utility: bool,
    pub page: usize,
    pub downloads_stats: DownloadsStatsSnapshot,
    pub validated: bool,
    pub validation_passed: Option<bool>,
    pub validation_active: bool,
    pub validation_status: String,
    pub completed_base: Option<Vec<String>>,
    pub finished: bool,
    pub phase_failed: bool,
    pub installing_active: bool,
    pub installing_failed: bool,
    pub busy: bool,
    pub sharing_edit_blocked: bool,
    pub selection_summary: Option<String>,
    pub selected_base: usize,
    pub selected_widescreen: usize,
    pub recent_logs: Vec<String>,
}

#[derive(Deserialize)]
#[serde(tag = "cmd", rename_all = "snake_case")]
enum Request {
    Snapshot,
    ScrollIntoView { id: String },
    Click { id: String },
    SetText { id: String, text: String },
    Key { key: String },
}

#[derive(Serialize)]
struct Response {
    ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<String>,
    snapshot: Snapshot,
}

struct Envelope {
    request: Request,
    reply: Sender<Response>,
}

struct InFlight {
    reply: Sender<Response>,
    error: Option<String>,
    remaining_frames: u8,
}

pub(super) struct Bridge {
    path: PathBuf,
    #[cfg(not(unix))]
    address: std::net::SocketAddr,
    rx: Receiver<Envelope>,
    repaint_slot: Arc<Mutex<Option<egui::Context>>>,
    stop: Arc<AtomicBool>,
    listener_thread: Option<JoinHandle<()>>,
    frame: u64,
    last_modals: Vec<String>,
    last_controls: Vec<ControlRecord>,
    in_flight: Option<InFlight>,
}

impl Bridge {
    pub fn bind(path: &Path) -> Result<Self> {
        ensure!(
            !path.as_os_str().is_empty(),
            "--automation-socket requires a non-empty path"
        );
        if let Some(parent) = path.parent()
            && !parent.as_os_str().is_empty()
        {
            std::fs::create_dir_all(parent).with_context(|| {
                format!(
                    "Failed to create automation socket directory {}",
                    parent.display()
                )
            })?;
        }
        let (tx, rx) = mpsc::channel::<Envelope>();
        let repaint_slot: Arc<Mutex<Option<egui::Context>>> = Arc::new(Mutex::new(None));
        let stop = Arc::new(AtomicBool::new(false));
        #[cfg(not(unix))]
        let mut address = "127.0.0.1:0".parse().unwrap();
        let listener_thread = spawn_listener(
            path,
            tx,
            repaint_slot.clone(),
            stop.clone(),
            #[cfg(not(unix))]
            &mut address,
        )?;
        ACTIVE.store(true, Ordering::Release);
        Ok(Self {
            path: path.to_path_buf(),
            #[cfg(not(unix))]
            address,
            rx,
            repaint_slot,
            stop,
            listener_thread: Some(listener_thread),
            frame: 0,
            last_modals: Vec::new(),
            last_controls: Vec::new(),
            in_flight: None,
        })
    }

    pub fn attach_context(&self, ctx: &egui::Context) {
        if let Ok(mut guard) = self.repaint_slot.lock() {
            *guard = Some(ctx.clone());
        }
    }

    pub fn raw_input_hook(&mut self, ctx: &egui::Context, raw_input: &mut egui::RawInput) {
        if self.in_flight.is_some() {
            return;
        }
        if self.frame == 0 {
            return;
        }
        let Ok(envelope) = self.rx.try_recv() else {
            return;
        };
        let top_modal = self.last_modals.last().map(String::as_str);
        let mut error = None;
        let mut remaining_frames = 1u8;
        match envelope.request {
            Request::Snapshot => {
                remaining_frames = 1;
            }
            Request::ScrollIntoView { id } => {
                match self.last_controls.iter().find(|c| c.id == id) {
                    Some(control) => {
                        raw_input.events.push(egui::Event::AccessKitActionRequest(
                            egui::accesskit::ActionRequest {
                                action: egui::accesskit::Action::ScrollIntoView,
                                target: egui::accesskit::NodeId::from(control.egui_id.value()),
                                data: None,
                            },
                        ));
                        remaining_frames = 2;
                    }
                    None => error = Some(format!("control_not_found:{id}")),
                }
            }
            Request::Click { id } => match self.last_controls.iter().find(|c| c.id == id) {
                None => error = Some(format!("control_not_found:{id}")),
                Some(control) if top_modal.is_some() && control.modal.as_deref() != top_modal => {
                    error = Some(format!("modal_blocking:{}", top_modal.unwrap_or_default()));
                }
                Some(control) if !control.enabled => {
                    error = Some(format!("control_disabled:{id}"));
                }
                Some(control) => {
                    let target = egui::accesskit::NodeId::from(control.egui_id.value());
                    raw_input.events.push(egui::Event::AccessKitActionRequest(
                        egui::accesskit::ActionRequest {
                            action: egui::accesskit::Action::ScrollIntoView,
                            target,
                            data: None,
                        },
                    ));
                    raw_input.events.push(egui::Event::AccessKitActionRequest(
                        egui::accesskit::ActionRequest {
                            action: egui::accesskit::Action::Click,
                            target,
                            data: None,
                        },
                    ));
                    remaining_frames = 2;
                }
            },
            Request::SetText { id, text } => match self.last_controls.iter().find(|c| c.id == id) {
                None => error = Some(format!("control_not_found:{id}")),
                Some(control) if top_modal.is_some() && control.modal.as_deref() != top_modal => {
                    error = Some(format!("modal_blocking:{}", top_modal.unwrap_or_default()));
                }
                Some(control) if !control.enabled => {
                    error = Some(format!("control_disabled:{id}"));
                }
                Some(control) => {
                    let widget_id = control.egui_id;
                    ctx.memory_mut(|m| m.request_focus(widget_id));
                    raw_input.events.push(egui::Event::AccessKitActionRequest(
                        egui::accesskit::ActionRequest {
                            action: egui::accesskit::Action::ScrollIntoView,
                            target: egui::accesskit::NodeId::from(widget_id.value()),
                            data: None,
                        },
                    ));
                    for pressed in [true, false] {
                        raw_input.events.push(egui::Event::Key {
                            key: egui::Key::A,
                            physical_key: None,
                            pressed,
                            repeat: false,
                            modifiers: egui::Modifiers::COMMAND,
                        });
                    }
                    for pressed in [true, false] {
                        raw_input.events.push(egui::Event::Key {
                            key: egui::Key::Backspace,
                            physical_key: None,
                            pressed,
                            repeat: false,
                            modifiers: egui::Modifiers::NONE,
                        });
                    }
                    if !text.is_empty() {
                        raw_input.events.push(egui::Event::Paste(text));
                    }
                    remaining_frames = 2;
                }
            },
            Request::Key { key } => {
                let mapped = match key.as_str() {
                    "Escape" | "escape" => Some(egui::Key::Escape),
                    "Enter" | "enter" => Some(egui::Key::Enter),
                    _ => None,
                };
                match mapped {
                    Some(egui_key) => {
                        for pressed in [true, false] {
                            raw_input.events.push(egui::Event::Key {
                                key: egui_key,
                                physical_key: None,
                                pressed,
                                repeat: false,
                                modifiers: egui::Modifiers::NONE,
                            });
                        }
                        remaining_frames = 2;
                    }
                    None => error = Some(format!("unsupported_key:{key}")),
                }
            }
        }
        self.in_flight = Some(InFlight {
            reply: envelope.reply,
            error,
            remaining_frames,
        });
    }

    pub fn finish_frame(&mut self, ctx: &egui::Context, state: AppStateSnapshot) {
        self.frame = self.frame.wrapping_add(1);
        let (modals, records) = CAPTURE.with(|cell| {
            let mut capture = cell.borrow_mut();
            capture.capturing = false;
            (
                std::mem::take(&mut capture.modals),
                std::mem::take(&mut capture.controls),
            )
        });
        let top_modal = modals.last().map(String::as_str);
        let controls = records
            .iter()
            .map(|c| ControlSnapshot {
                id: c.id.clone(),
                label: c.label.clone(),
                enabled: c.enabled && (top_modal.is_none() || c.modal.as_deref() == top_modal),
                checked: c.checked,
                rect: [c.rect.min.x, c.rect.min.y, c.rect.max.x, c.rect.max.y],
            })
            .collect();
        self.last_modals = modals.clone();
        self.last_controls = records;
        if let Some(mut op) = self.in_flight.take() {
            op.remaining_frames = op.remaining_frames.saturating_sub(1);
            if op.remaining_frames == 0 {
                let snapshot = Snapshot {
                    frame: self.frame,
                    wizard_page: state.wizard_page,
                    utility: state.utility,
                    page: state.page,
                    modals,
                    controls,
                    downloads_stats: state.downloads_stats,
                    validated: state.validated,
                    validation_passed: state.validation_passed,
                    validation_active: state.validation_active,
                    validation_status: state.validation_status,
                    completed_base: state.completed_base,
                    finished: state.finished,
                    phase_failed: state.phase_failed,
                    installing_active: state.installing_active,
                    installing_failed: state.installing_failed,
                    busy: state.busy,
                    sharing_edit_blocked: state.sharing_edit_blocked,
                    selection_summary: state.selection_summary,
                    selected_base: state.selected_base,
                    selected_widescreen: state.selected_widescreen,
                    recent_logs: state.recent_logs,
                };
                let _ = op.reply.send(Response {
                    ok: op.error.is_none(),
                    error: op.error,
                    snapshot,
                });
            } else {
                self.in_flight = Some(op);
                ctx.request_repaint();
            }
        } else if self.frame == 1 {
            // Wake one follow-up frame if a socket client sent its first request before frame 1 settled.
            ctx.request_repaint();
        }
    }
}

impl Drop for Bridge {
    fn drop(&mut self) {
        ACTIVE.store(false, Ordering::Release);
        self.stop.store(true, Ordering::Release);
        #[cfg(unix)]
        {
            let _ = std::os::unix::net::UnixStream::connect(&self.path);
            if let Ok(meta) = std::fs::symlink_metadata(&self.path) {
                use std::os::unix::fs::FileTypeExt;
                if meta.file_type().is_socket() {
                    let _ = std::fs::remove_file(&self.path);
                }
            }
        }
        #[cfg(not(unix))]
        let _ = std::net::TcpStream::connect(self.address);
        if let Some(handle) = self.listener_thread.take() {
            let _ = handle.join();
        }
        #[cfg(not(unix))]
        let _ = std::fs::remove_file(&self.path);
    }
}

fn handle_client_stream<R: Read, W: Write>(
    reader: R,
    mut writer: W,
    tx: &Sender<Envelope>,
    repaint_slot: &Mutex<Option<egui::Context>>,
    stop: &AtomicBool,
    token: Option<&str>,
) {
    let mut reader = BufReader::new(reader);
    let mut line = String::new();
    loop {
        if stop.load(Ordering::Acquire) {
            break;
        }
        let read = match (&mut reader)
            .take((65_536 - line.len()) as u64)
            .read_line(&mut line)
        {
            Ok(0) => break,
            Ok(n) => n,
            Err(err)
                if matches!(
                    err.kind(),
                    std::io::ErrorKind::WouldBlock
                        | std::io::ErrorKind::TimedOut
                        | std::io::ErrorKind::Interrupted
                ) =>
            {
                continue;
            }
            Err(_) => break,
        };
        if line.len() >= 65_536 && !line.ends_with('\n') {
            let _ = writeln!(writer, "{{\"ok\":false,\"error\":\"request_too_large\"}}");
            break;
        }
        if read > 0 && !line.ends_with('\n') {
            continue;
        }
        let complete = std::mem::take(&mut line);
        let trimmed = complete.trim();
        if trimmed.is_empty() {
            continue;
        }
        if let Some(expected) = token {
            let value = serde_json::from_str::<serde_json::Value>(trimmed).ok();
            let supplied = value
                .as_ref()
                .and_then(|v| v.get("token"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let mut difference = supplied.len() ^ expected.len();
            for (index, byte) in expected.bytes().enumerate() {
                difference |=
                    usize::from(byte ^ supplied.as_bytes().get(index).copied().unwrap_or(0));
            }
            if difference != 0 {
                let _ = writeln!(writer, "{{\"ok\":false,\"error\":\"unauthorized\"}}");
                let _ = writer.flush();
                break;
            }
        }
        let request: Request = match serde_json::from_str(trimmed) {
            Ok(req) => req,
            Err(err) => {
                let payload = serde_json::json!({
                    "ok": false,
                    "error": format!("invalid_request:{err}"),
                });
                let _ = writeln!(writer, "{payload}");
                let _ = writer.flush();
                continue;
            }
        };
        let (reply_tx, reply_rx) = mpsc::channel();
        if tx
            .send(Envelope {
                request,
                reply: reply_tx,
            })
            .is_err()
        {
            break;
        }
        if let Ok(guard) = repaint_slot.lock()
            && let Some(ctx) = guard.as_ref()
        {
            ctx.request_repaint();
        }
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
        let reply = loop {
            if stop.load(Ordering::Acquire) {
                return;
            }
            match reply_rx.recv_timeout(std::time::Duration::from_millis(100)) {
                Err(mpsc::RecvTimeoutError::Timeout) if std::time::Instant::now() < deadline => {
                    continue;
                }
                result => break result,
            }
        };
        match reply {
            Ok(response) => {
                if let Ok(encoded) = serde_json::to_string(&response)
                    && (writeln!(writer, "{encoded}").is_err() || writer.flush().is_err())
                {
                    break;
                }
            }
            Err(_) => {
                let _ = writeln!(writer, "{{\"ok\":false,\"error\":\"frame_timeout\"}}");
                let _ = writer.flush();
                break;
            }
        }
    }
}

#[cfg(unix)]
fn spawn_listener(
    path: &Path,
    tx: Sender<Envelope>,
    repaint_slot: Arc<Mutex<Option<egui::Context>>>,
    stop: Arc<AtomicBool>,
) -> Result<JoinHandle<()>> {
    use std::os::unix::{
        fs::{FileTypeExt, PermissionsExt},
        net::UnixListener,
    };
    static UMASK_LOCK: Mutex<()> = Mutex::new(());
    if let Ok(meta) = std::fs::symlink_metadata(path) {
        if meta.file_type().is_socket() {
            std::fs::remove_file(path)
                .with_context(|| format!("Failed to remove stale socket {}", path.display()))?;
        } else {
            bail!(
                "Refusing to overwrite existing non-socket path {}",
                path.display()
            );
        }
    }
    let listener = {
        let _guard = UMASK_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        // SAFETY: `umask` only mutates the process file-creation mask and is serialized by `UMASK_LOCK`.
        let previous = unsafe { libc::umask(0o077) };
        let bound = UnixListener::bind(path);
        // SAFETY: restoring the previous process umask.
        unsafe {
            libc::umask(previous);
        }
        bound.with_context(|| format!("Failed to bind automation socket {}", path.display()))?
    };
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))
        .with_context(|| format!("Failed to chmod 0600 {}", path.display()))?;
    std::thread::Builder::new()
        .name("ui-automation".into())
        .spawn(move || {
            for incoming in listener.incoming() {
                if stop.load(Ordering::Acquire) {
                    break;
                }
                let Ok(stream) = incoming else {
                    continue;
                };
                if stream
                    .set_read_timeout(Some(std::time::Duration::from_millis(100)))
                    .is_err()
                    || stream
                        .set_write_timeout(Some(std::time::Duration::from_millis(100)))
                        .is_err()
                {
                    continue;
                }
                let Ok(writer) = stream.try_clone() else {
                    continue;
                };
                handle_client_stream(stream, writer, &tx, &repaint_slot, &stop, None);
            }
        })
        .context("Failed to spawn automation socket listener")
}

#[cfg(not(unix))]
fn spawn_listener(
    path: &Path,
    tx: Sender<Envelope>,
    repaint_slot: Arc<Mutex<Option<egui::Context>>>,
    stop: Arc<AtomicBool>,
    address: &mut std::net::SocketAddr,
) -> Result<JoinHandle<()>> {
    use std::net::TcpListener;
    if std::fs::symlink_metadata(path).is_ok_and(|m| m.file_type().is_symlink()) {
        bail!(
            "Refusing symlink automation address file {}",
            path.display()
        );
    }
    let listener = TcpListener::bind("127.0.0.1:0")
        .context("Failed to bind 127.0.0.1 loopback automation listener")?;
    let local = listener.local_addr()?;
    *address = local;
    let token: String = rand::random::<[u8; 32]>()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    write_private_descriptor(
        path,
        &serde_json::json!({"port": local.port(), "token": token}).to_string(),
    )
    .with_context(|| format!("Failed to write automation address to {}", path.display()))?;
    std::thread::Builder::new()
        .name("ui-automation".into())
        .spawn(move || {
            for incoming in listener.incoming() {
                if stop.load(Ordering::Acquire) {
                    break;
                }
                let Ok(stream) = incoming else {
                    continue;
                };
                if stream
                    .set_read_timeout(Some(std::time::Duration::from_millis(100)))
                    .is_err()
                    || stream
                        .set_write_timeout(Some(std::time::Duration::from_millis(100)))
                        .is_err()
                {
                    continue;
                }
                let Ok(writer) = stream.try_clone() else {
                    continue;
                };
                handle_client_stream(stream, writer, &tx, &repaint_slot, &stop, Some(&token));
            }
        })
        .context("Failed to spawn automation TCP listener")
}

#[cfg(windows)]
fn write_private_descriptor(path: &Path, content: &str) -> std::io::Result<()> {
    use std::os::windows::{ffi::OsStrExt, io::FromRawHandle};
    use windows_sys::Win32::{
        Foundation::{GENERIC_WRITE, INVALID_HANDLE_VALUE, LocalFree},
        Security::{
            Authorization::ConvertStringSecurityDescriptorToSecurityDescriptorW,
            SECURITY_ATTRIBUTES,
        },
        Storage::FileSystem::{CREATE_NEW, CreateFileW, FILE_ATTRIBUTE_NORMAL},
    };
    let name: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    let acl: Vec<u16> = "D:P(A;;FA;;;OW)".encode_utf16().chain(Some(0)).collect();
    let mut descriptor = std::ptr::null_mut();
    // SAFETY: NUL-terminated strings and out-pointer remain valid for each call.
    unsafe {
        if ConvertStringSecurityDescriptorToSecurityDescriptorW(
            acl.as_ptr(),
            1,
            &mut descriptor,
            std::ptr::null_mut(),
        ) == 0
        {
            return Err(std::io::Error::last_os_error());
        }
        let attributes = SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: descriptor,
            bInheritHandle: 0,
        };
        let handle = CreateFileW(
            name.as_ptr(),
            GENERIC_WRITE,
            0,
            &attributes,
            CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL,
            std::ptr::null_mut(),
        );
        LocalFree(descriptor);
        if handle == INVALID_HANDLE_VALUE {
            return Err(std::io::Error::last_os_error());
        }
        std::fs::File::from_raw_handle(handle).write_all(content.as_bytes())
    }
}

#[cfg(all(not(unix), not(windows)))]
fn write_private_descriptor(_path: &Path, _content: &str) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "Owner-only automation descriptors are unsupported on this platform",
    ))
}
