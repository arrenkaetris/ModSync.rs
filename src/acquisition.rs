//! Shared acquisition types: where an archive can come from and what happened to it.
//!
//! Every frontend (CLI, GUI) formats these facts; none re-derives them. The orchestrator
//! in `download_orchestrator` decides source order, fallback and supersession.
use crate::download_hosts::Provider;
use anyhow::Result;
use serde::Serialize;
use std::{
    net::SocketAddr,
    path::{Path, PathBuf},
    sync::atomic::AtomicBool,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase", tag = "kind", content = "provider")]
pub enum SourceKind {
    Existing,
    Origin(Provider),
    Peer,
    Manual,
}

/// Why a person must finish this download in a browser.
///
/// `LoginRequired`, `Captcha`, `FreeUserWait` and `HtmlLanding` are gates: the target ends
/// with no Peer fallback, because a peer copy must not get around a host gate.
/// `Unsupported` (host not automated) may fall back to Peer when share-eligible.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub enum ManualReason {
    LoginRequired,
    Captcha,
    HtmlLanding,
    FreeUserWait,
    Unsupported,
}

impl ManualReason {
    pub fn is_gate(self) -> bool {
        !matches!(self, Self::Unsupported)
    }
}

/// A peer the tunnel proxy can reach. librqbit's SOCKS path dials a `SocketAddr`.
/// Peers come only from the tunnel's discovery or from entries the user types;
/// guide-authored peer addresses are never honored.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize)]
pub struct PeerEndpoint(pub SocketAddr);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub enum OriginRequirement {
    /// Direct HTTPS, or an nxm link carrying key+expires.
    None,
    /// A nexusmods.com URL with an API key. `run` validates premium once per run.
    NexusPremium,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase", tag = "type")]
pub enum Source {
    /// A verified local file satisfies the target.
    Existing { path: PathBuf },
    /// Direct HTTPS or a host API.
    Origin {
        url: String,
        provider: Provider,
        requires: OriginRequirement,
    },
    /// Only with an authored sha256 and magnet; peers from user settings only.
    Peer {
        magnet: String,
        sha256: String,
        peers: Vec<PeerEndpoint>,
    },
    /// Terminal; never automated around.
    Manual { url: String, reason: ManualReason },
}

impl Source {
    pub fn kind(&self) -> SourceKind {
        match self {
            Self::Existing { .. } => SourceKind::Existing,
            Self::Origin { provider, .. } => SourceKind::Origin(*provider),
            Self::Peer { .. } => SourceKind::Peer,
            Self::Manual { .. } => SourceKind::Manual,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ArchiveTarget {
    pub component_guid: String,
    /// The `ResourceRegistry` key this target came from; write-back goes here.
    pub registry_url: String,
    /// `None` until an origin reveals it. Always exactly one normal path component.
    pub filename: Option<String>,
    /// `ResourceRegistry[url].ContentHashSHA256`.
    pub expected_sha256: Option<String>,
    /// Already in fallback order.
    pub sources: Vec<Source>,
    /// Set by `download_orchestrator::plan` when this target is in a group of targets
    /// that may publish one file (directly or through other members) and is not the
    /// group's first target; `None` for a group's owner.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub shared_destination: Option<SharedDestination>,
}

/// Links a target to its group's owner: the unlinked target with the group's lowest plan
/// index. A group is every target connected by "may publish one file", so a member can
/// be linked through a later one. A group runs in one worker, owner first, then its
/// linked targets in plan order, so targets that may publish one file never transfer at
/// the same time. The kind says only whether the registry URL is the owner's.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase", tag = "kind", content = "targetIndex")]
pub enum SharedDestination {
    /// The owner's registry URL.
    SameUrl(usize),
    /// Another registry URL.
    DifferentUrl(usize),
}

impl SharedDestination {
    pub fn owner(self) -> usize {
        match self {
            Self::SameUrl(owner) | Self::DifferentUrl(owner) => owner,
        }
    }
}

impl ArchiveTarget {
    /// Where an acquirer publishes: the file path when the name is known, otherwise the
    /// directory itself. In the directory case the acquirer names the file after transfer
    /// and applies `download::one_component` before publish. A known name that is not
    /// exactly one normal path component is refused here, before any join, whoever built
    /// the target.
    pub fn destination(&self, source_dir: &Path) -> Result<PathBuf> {
        Ok(match &self.filename {
            Some(name) => source_dir.join(crate::download::one_component(name)?),
            None => source_dir.to_path_buf(),
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Acquired {
    pub path: PathBuf,
    pub sha256: String,
}

/// One acquisition source. Implementations must remove their temp file on every error path,
/// publish only after verification, and report a gate as `download::FailureClass::ManualRequired`.
pub trait Acquire: Send + Sync {
    fn kind(&self) -> SourceKind;
    fn acquire(
        &self,
        target: &ArchiveTarget,
        destination: &Path,
        cancelled: &AtomicBool,
        on: &mut dyn FnMut(AcquisitionEvent),
    ) -> Result<Acquired>;

    /// Enrolls a verified completed archive into concurrent peer seeding while
    /// the remaining downloads in the session run.
    fn enroll_concurrent_seed(&self, _target: &ArchiveTarget, _path: &Path, _sha256: &str) {}
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub enum SkipReason {
    AlreadyPresent,
    UrlDisabled,
    AllFilesFlaggedFalse,
    ResolutionMismatch,
    UnsafeFilename,
    InvalidUrl,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase", tag = "phase")]
pub enum Phase {
    Resolving,
    Transferring {
        bytes: u64,
        total: Option<u64>,
        /// librqbit fact; `None` for Origin.
        peers: Option<u32>,
    },
    Verifying,
    Completed {
        path: PathBuf,
        sha256: String,
    },
    Skipped {
        reason: SkipReason,
    },
    SourceFailed {
        error: String,
        will_fallback: bool,
    },
    /// Decided by the orchestrator, never by error text.
    Superseded,
    ManualRequired {
        url: String,
        reason: ManualReason,
    },
    Cancelled,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct AcquisitionEvent {
    pub target_index: usize,
    pub component_guid: String,
    pub filename: Option<String>,
    pub source: SourceKind,
    pub phase: Phase,
}
