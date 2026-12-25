"""Interactive 4-view Textual TUI package for DaruiUpdater (FR-10)."""

from darui.tui.app import (
    DEFAULT_DEBOUNCE_SECONDS,
    DEFAULT_EXTERNAL_TIMEOUT_MS,
    MIN_TERMINAL_HEIGHT,
    MIN_TERMINAL_WIDTH,
    DaruiApp,
    HealthProbeSnapshot,
    HelpModal,
    IgSearchModal,
    IgSearchSelection,
    StageResultModal,
    draft_path_for_batch,
    load_draft,
    run_tui,
    save_draft_atomic,
)

__all__ = [
    "DEFAULT_DEBOUNCE_SECONDS",
    "DEFAULT_EXTERNAL_TIMEOUT_MS",
    "MIN_TERMINAL_HEIGHT",
    "MIN_TERMINAL_WIDTH",
    "DaruiApp",
    "HealthProbeSnapshot",
    "HelpModal",
    "IgSearchModal",
    "IgSearchSelection",
    "StageResultModal",
    "draft_path_for_batch",
    "load_draft",
    "run_tui",
    "save_draft_atomic",
]
