"""Job execution context."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pcswitcher.confirmer import Confirmer
    from pcswitcher.events import EventBus
    from pcswitcher.executor import LocalExecutor, RemoteExecutor
    from pcswitcher.jobs.packages.review import Reviewer, ReviewPolicy


@dataclass(frozen=True)
class JobContext:
    """Context provided to jobs at execution time."""

    config: dict[str, Any]  # Job-specific config (validated)
    source: LocalExecutor
    target: RemoteExecutor
    event_bus: EventBus  # For logging and progress
    session_id: str
    source_hostname: str
    target_hostname: str
    dry_run: bool = False  # If True, skip state-modifying operations
    allow_first_sync: bool = False  # If True, auto-approve first-sync overwrite (ADR-015)
    # Interactive confirmation gate for destructive job actions (ADR-015 refinement).
    # Optional so lightweight test contexts can omit it; jobs that prompt assert it is set.
    confirmer: Confirmer | None = None
    # Per-manager batched review for package jobs (`PKG-FR-BATCHED`). Optional for the same reason
    # `confirmer` is: lightweight unit-test contexts construct `JobContext` without one, so
    # tests that never reach a review keep working; a `PackageSyncJob.execute()` that does
    # reach one asserts it is set rather than silently applying unreviewed diffs.
    reviewer: Reviewer | None = None
    # What `--apply-package-installs` / `--apply-package-removals` answer for this run (issue
    # #245). The SAME object the orchestrator gave the reviewer, which is what actually
    # answers the groups; a package job reads it to tell "the command line answered this
    # review" from "nobody did" — two cases `ReviewOutcome.was_interactive` cannot separate,
    # since it stays a statement about a human (`sync_core.PackageSyncJob.execute`). `None`
    # means no flag was passed, which is what every lightweight test context wants.
    review_policy: ReviewPolicy | None = None
    # SSH username on the target, resolved from the live asyncssh connection.
    # Optional so existing lightweight test contexts (which don't set up a real connection)
    # keep working; jobs that need it fall back to getpass.getuser() when None.
    target_username: str | None = None
    # Read-only enablement map for ALL sync jobs (not just this one), keyed by job name,
    # so a job can ask whether a sibling is enabled (e.g. plan 02-10 gates folder_sync's
    # package-path exclusions on flatpak_sync/snap_sync being enabled). `config` above
    # stays job-specific — widening it would silently change what every existing job sees
    # (e.g. folder_sync expects its own section at config["folders"]). Optional with a
    # `None` default so the lightweight `JobContext(...)` constructions in existing unit
    # tests keep working; `None` means "no siblings known", reproducing today's behavior.
    enabled_sync_jobs: Mapping[str, bool] | None = None
    # Hands the orchestrator the `refresh.hold` the target is to END the run with (None = no
    # hold). A job cannot write the option itself: the run's own snapd pause occupies it until
    # cleanup, and cleanup would overwrite whatever was written underneath. Optional for the
    # same reason `reviewer` is.
    adopt_target_snap_hold: Callable[[str | None], None] | None = None
