//! Owned read-only archive inspection for the installer's shared selection graph.
use super::App;
use anyhow::{Context, Result};
use modsync::{
    Engine, Guide, Settings,
    selection::{Action, Availability},
};
use std::{
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread::JoinHandle,
};

fn selection_messages(
    components: &[modsync::Component],
    outcome: modsync::selection::Outcome,
) -> Vec<String> {
    let mut messages: Vec<_> = outcome
        .warnings
        .into_iter()
        .map(|warning| format!("Selection warning: {warning}"))
        .collect();
    for guid in outcome.auto_selected {
        messages.push(format!(
            "Selection: auto-selected {}",
            modsync::selection::describe(components, &guid)
        ));
    }
    for guid in outcome.auto_deselected {
        messages.push(format!(
            "Selection: auto-deselected {}",
            modsync::selection::describe(components, &guid)
        ));
    }
    messages
}

struct Prepared {
    guide: Guide,
    availability: Availability,
    warnings: Vec<String>,
    receipt: Option<String>,
}
struct Finished {
    stamp: String,
    result: Result<Prepared>,
}

#[derive(Default)]
pub(super) struct State {
    worker: Option<JoinHandle<Finished>>,
    cancelled: Arc<AtomicBool>,
    auto: bool,
    cancelled_on_leave: bool,
    attempted: String,
    pub stamp: String,
    pub availability: Availability,
    pub status: String,
    pub receipt: Option<String>,
}
impl State {
    pub fn busy(&self) -> bool {
        self.worker.is_some()
    }
}
impl Drop for State {
    fn drop(&mut self) {
        self.cancelled.store(true, Ordering::Release);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}
impl App {
    pub(super) fn start_selection(&mut self, action: Option<Action>) {
        self.start_selection_inner(action, false, false);
    }

    pub(super) fn start_selection_with_receipt(
        &mut self,
        action: Option<Action>,
        receipt_requested: bool,
    ) {
        self.start_selection_inner(action, receipt_requested, false);
    }

    fn start_selection_inner(
        &mut self,
        action: Option<Action>,
        receipt_requested: bool,
        auto: bool,
    ) {
        if self.selection_panel.busy() || self.receiver.is_some() || self.sharing.closing {
            return;
        }
        self.selection_panel.receipt = None;
        if let Some(action) = &action
            && matches!(
                action,
                Action::DeselectBase
                    | Action::SetComponent {
                        selected: false,
                        ..
                    }
                    | Action::SetOption {
                        selected: false,
                        ..
                    }
                    | Action::SetWidescreen {
                        selected: false,
                        ..
                    }
                    | Action::SetGroup {
                        selected: false,
                        ..
                    }
            )
        {
            if let Some(guide) = &mut self.guide {
                match modsync::selection::apply(&mut guide.components, None, action.clone()) {
                    Ok(outcome) => self
                        .logs
                        .extend(selection_messages(&guide.components, outcome)),
                    Err(error) => self.logs.push(format!("Selection failed: {error:#}")),
                }
                self.invalidate_validation();
            }
            return;
        }
        self.refresh_input_stamp();
        let Some(mut guide) = self.guide.clone() else {
            return;
        };
        let stamp = self.input_stamp.clone();
        let mods = self.mods.clone();
        let game = self.game.clone();
        let scratch = self.scratch.clone();
        let budget = self.expanded_budget.clone();
        let case_insensitive = self.desktop.settings.case_insensitive_pathing;
        let completed = self.completed_base.clone().unwrap_or_default();
        self.selection_panel.attempted = stamp.clone();
        self.selection_panel.cancelled = Arc::new(AtomicBool::new(false));
        self.selection_panel.auto = auto;
        self.selection_panel.cancelled_on_leave = false;
        let cancelled = self.selection_panel.cancelled.clone();
        let repaint = self.repaint.clone();
        self.selection_panel.status = "Checking local archives and required dependencies…".into();
        self.selection_panel.worker = Some(std::thread::spawn(move || {
            let result = std::panic::catch_unwind(|| -> Result<_> {
                let mut settings = Settings::new(Path::new(&mods), Path::new(&game))?;
                settings.cancelled = cancelled;
                if !scratch.is_empty() {
                    settings.archive.scratch_dir = Some(scratch.into());
                }
                if !budget.trim().is_empty() {
                    settings.archive.max_expanded_bytes = Some(
                        budget
                            .trim()
                            .parse()
                            .context("Invalid expanded-byte budget")?,
                    );
                }
                let detected = Some(modsync::game::detect(&settings.roots.game));
                let engine = Engine::new_with_case_insensitive_pathing(settings, case_insensitive)?;
                let (outcome, availability) = engine.select_available_with_completed(
                    &mut guide.components,
                    detected,
                    action.unwrap_or(Action::EnforceGame),
                    &completed,
                )?;
                let warnings = selection_messages(&guide.components, outcome);
                let receipt = if receipt_requested {
                    Some(serde_json::to_string_pretty(
                        &engine.selection_receipt(&guide)?,
                    )?)
                } else {
                    None
                };
                Ok(Prepared {
                    guide,
                    availability,
                    warnings,
                    receipt,
                })
            })
            .unwrap_or_else(|_| {
                Err(anyhow::anyhow!(
                    "Archive selection inspection stopped unexpectedly"
                ))
            });
            if let Some(ctx) = repaint {
                ctx.request_repaint();
            }
            Finished { stamp, result }
        }));
    }

    pub(super) fn poll_selection(&mut self) {
        self.refresh_input_stamp();
        let wizard_selecting = self.wizard.as_ref().map(|wizard| {
            matches!(
                wizard.current(),
                modsync::wizard::Page::ModSelection | modsync::wizard::Page::WidescreenModSelection
            )
        });
        let in_selection_view = match wizard_selecting {
            Some(selecting) if !self.utility => selecting,
            _ => self.page == 1,
        };
        let auto_selecting = match wizard_selecting {
            Some(selecting) => !self.utility && selecting,
            None => self.page == 1,
        };
        if self.selection_panel.stamp != self.input_stamp {
            self.selection_panel.receipt = None;
        }
        if self.selection_panel.busy() && self.selection_panel.auto && !in_selection_view {
            self.selection_panel.cancelled_on_leave = true;
            self.selection_panel
                .cancelled
                .store(true, Ordering::Release);
        }
        if self.sharing.closing || self.selection_panel.attempted != self.input_stamp {
            self.selection_panel
                .cancelled
                .store(true, Ordering::Release);
        }
        if self
            .selection_panel
            .worker
            .as_ref()
            .is_some_and(|worker| worker.is_finished())
        {
            let worker = self
                .selection_panel
                .worker
                .take()
                .expect("finished selection worker");
            let cancelled_on_leave = std::mem::take(&mut self.selection_panel.cancelled_on_leave);
            self.selection_panel.auto = false;
            match worker.join() {
                Ok(finished) if finished.stamp == self.input_stamp && !self.sharing.closing => {
                    match finished.result {
                        Ok(Prepared {
                            guide,
                            availability,
                            warnings,
                            receipt,
                        }) => {
                            self.selection_panel.receipt = receipt;
                            self.guide = Some(guide);
                            self.invalidate_validation();
                            self.refresh_input_stamp();
                            self.logs.extend(warnings);
                            self.selection_panel.status = format!(
                                "{} unavailable mod/option(s). Unavailable selections were cleared; refresh after changing archives.",
                                availability.unavailable.len()
                            );
                            self.selection_panel.availability = availability;
                            self.selection_panel.stamp = self.input_stamp.clone();
                            self.selection_panel.attempted = self.input_stamp.clone();
                        }
                        Err(_) if cancelled_on_leave => {
                            self.selection_panel.stamp.clear();
                            self.selection_panel.status =
                                "Archive selection check paused; return to selection or refresh to recheck."
                                    .into();
                        }
                        Err(error) => {
                            self.invalidate_validation();
                            self.selection_panel.stamp.clear();
                            self.selection_panel.status =
                                format!("Archive selection checks unavailable: {error:#}");
                        }
                    }
                }
                Ok(_) => {
                    self.selection_panel.status =
                        "Inputs changed; archive selection results discarded.".into()
                }
                Err(_) => self.selection_panel.status = "Archive selection worker failed.".into(),
            }
        }
        if auto_selecting
            && !self.selection_panel.busy()
            && self.guide.is_some()
            && !self.mods.trim().is_empty()
            && !self.game.trim().is_empty()
            && self.selection_panel.attempted != self.input_stamp
        {
            self.start_selection_inner(None, false, true);
        }
    }
}
