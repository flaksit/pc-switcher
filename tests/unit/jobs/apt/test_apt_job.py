"""`AptSyncJob`'s own contract: the plan/apply split, the review groups it carves, and validate().

Split out of the former single `test_apt_sync.py`.
"""

from __future__ import annotations

import dataclasses
import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pcswitcher.config import Configuration
from pcswitcher.jobs import JobContext
from pcswitcher.jobs.apt_sync import AptSyncJob
from pcswitcher.jobs.apt_sync.commands import TARGET_SUDO_COMMANDS
from pcswitcher.jobs.packages.items import DiffAction, DiffClass
from pcswitcher.jobs.packages.probes import ProbeFailed
from pcswitcher.jobs.packages.review import (
    _REMOVAL_ACTIONS,
    REPO_CONFLICT_REVIEW_ACTION,
    REPO_REMOVAL_REVIEW_ACTION,
    Decision,
    _is_promotable_group,
    _is_removal_direction,
)
from pcswitcher.jobs.packages.sync_core import PackageItemFailures
from pcswitcher.models import CommandResult, Host, SyncAborted
from pcswitcher.orchestrator import Orchestrator
from tests.unit.jobs.apt.helpers import (
    _CHANGED_VENDOR,
    _DEB822_FOO,
    _NO_PACKAGES,
    _PIN_DIGEST_CMD,
    _POLICY_NO_CANDIDATE,
    _RIVAL_LIST,
    _SOURCE_SCAN_CMD,
    _STATUS_QUERY,
    _VENDOR_LIST,
    DPKG_QUERY_3,
    DRY_RUN_INSTALL,
    REAL_INSTALL,
    SHOWMANUAL_3,
    CountingReviewer,
    _policy_block,
    _policy_candidate,
    _repo_context,
    _scan_line,
    actionable_entry_ids,
    all_calls,
    decision_file,
    differing_repo_context,
    foo_source_responses,
    foo_target_side_effect,
    install_reviewer,
    installed_on_target,
    make_context,
    real_installs,
    respond_to,
    review_rounds,
    reviewed_groups,
    sha256_line,
    target_offers,
)


class TestPlanApplySplit:
    """plan() issues only read commands; execute() refuses without an accepted plan."""

    @pytest.mark.asyncio
    async def test_plan_issues_no_mutating_command(self) -> None:
        """H2."""
        context, _source, target = make_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, SHOWMANUAL_3, ""),
                "dpkg-query": CommandResult(0, DPKG_QUERY_3, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "", ""),
                "dpkg-query": CommandResult(0, "", ""),
            },
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        assert len(plan.diffs) == 3
        for cmd in all_calls(target):
            # `apt-get --dry-run` (simulate) IS expected during plan() — plan 02-05's
            # plan-time collateral simulation is read-only by design (`PKG-FR-BATCHED`/T-02-32).
            # `sudo find ... sha256sum` IS also expected — plan 02-06's repo-state
            # capture reads `/etc/apt/*` via sudo to guarantee access regardless of
            # file permissions; it is a read, never a write
            # (`PKG-FR-REPO-DERIVED`/`PKG-FR-KEY-COPY`/`PKG-FR-APT-IGNORES`).
            assert "apt-get install" not in cmd
            assert "sudo install" not in cmd
            assert "sudo rm" not in cmd
            assert "sudo apt-get" not in cmd
            assert "sudo cp" not in cmd

    @pytest.mark.asyncio
    async def test_execute_without_a_reviewer_raises_and_issues_no_command(self) -> None:
        context, _source, target = make_context()
        job = AptSyncJob(context)  # context.reviewer defaults to None

        with pytest.raises(AssertionError, match="no reviewer"):
            await job.execute()

        target.run_command.assert_not_called()


class TestDryRun:
    @pytest.mark.asyncio
    async def test_dry_run_issues_no_mutating_command(self) -> None:
        """J50."""
        context, _source, target = make_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-a\n", ""),
                "dpkg-query": CommandResult(0, "pkg-a\t1.0\n", ""),
            },
            target_responses={"apt-mark showmanual": CommandResult(0, "", "")},
            dry_run=True,
        )
        job = AptSyncJob(context)
        install_reviewer(job, {"apt:package:pkg-a": Decision.APPLY})

        await job.execute()

        # `apt-get --dry-run` (read-only plan-time collateral simulation) still runs even
        # under dry_run — dry_run only suppresses the REAL mutating command.
        for cmd in all_calls(target):
            assert "apt-get install" not in cmd


class TestContinueOnFailure:
    @pytest.mark.asyncio
    async def test_second_of_three_fails_all_attempted_one_failure_raised(self) -> None:
        """J19, J20."""
        clean_preview = CommandResult(0, "Inst dummy (1.0)\n", "")
        context, _source, target = make_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, SHOWMANUAL_3, ""),
                "dpkg-query": CommandResult(0, DPKG_QUERY_3, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "", ""),
                "dpkg-query": CommandResult(0, "", ""),
                "apt-cache policy": CommandResult(0, target_offers("pkg-a", "pkg-b", "pkg-c"), ""),
                f"{DRY_RUN_INSTALL} pkg-a": clean_preview,
                f"{DRY_RUN_INSTALL} pkg-b": clean_preview,
                f"{DRY_RUN_INSTALL} pkg-c": clean_preview,
                f"{REAL_INSTALL} pkg-a": (CommandResult(0, "", "")),
                f"{REAL_INSTALL} pkg-b": (CommandResult(1, "", "dpkg error for pkg-b")),
                f"{REAL_INSTALL} pkg-c": (CommandResult(0, "", "")),
            },
        )
        job = AptSyncJob(context)
        install_reviewer(
            job,
            {
                "apt:package:pkg-a": Decision.APPLY,
                "apt:package:pkg-b": Decision.APPLY,
                "apt:package:pkg-c": Decision.APPLY,
            },
        )

        with pytest.raises(PackageItemFailures) as exc_info:
            await job.execute()

        assert len(exc_info.value.failures) == 1
        assert exc_info.value.failures[0][0].item_id == "apt:package:pkg-b"

        commands = all_calls(target)
        real_installs = [c for c in commands if "sudo" in c and "apt-get install" in c]
        assert len(real_installs) == 3
        simulations = [c for c in commands if "apt-get --dry-run" in c]
        # 1 batched plan-time simulation (all three candidates) + 1 apply-time
        # simulation per approved item (`PKG-FR-BATCHED`/T-02-32's two-layer guard).
        assert len(simulations) == 4


class TestHoldsReachNoReviewGroup:
    """`PKG-FR-BLOCKS-DERIVED` — a hold replicates because the package it applies to does, so
    it reaches no review group in either direction and no package group absorbs one.
    """

    @pytest.mark.asyncio
    async def test_no_hold_in_either_direction_reaches_any_group(self) -> None:
        """B5, B6, H84 — a run carrying an install, a removal, a hold add and a hold removal
        puts four rows' worth of work through the review and asks about two of them.
        """
        context, _source, _target = make_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-install\npkg-common\nhold-add\n", ""),
                "dpkg-query": CommandResult(0, "pkg-install\t1.0\npkg-common\t1.0\nhold-add\t1.0\n", ""),
                "apt-mark showhold": CommandResult(0, "hold-add\n", ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-extra\npkg-common\nhold-add\nhold-drop\n", ""),
                "dpkg-query": CommandResult(0, "pkg-extra\t9.9\npkg-common\t1.0\nhold-add\t1.0\nhold-drop\t1.0\n", ""),
                "apt-mark showhold": CommandResult(0, "hold-drop\n", ""),
            },
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        assert {"apt:hold:hold-add", "apt:hold:hold-drop"} <= {diff.item_id for diff in plan.diffs}
        group_of = {entry.item_id: group for group in plan.groups for entry in group.entries}
        assert not any(item_id.startswith("apt:hold:") for item_id in group_of)

        # The package diffs still read as install/remove — the holds are simply not there.
        assert group_of["apt:package:pkg-install"].title == "Install apt packages on target-host?"
        assert group_of["apt:package:pkg-extra"].title == "Remove apt packages from target-host?"


class TestAHoldWithoutItsPackageEndsTheRun:
    """`PKG-FR-HOLD-WITHOUT-PACKAGE` — a hold naming a package the machine does not have
    freezes nothing while refusing every later attempt to install that name. It is a
    bookkeeping failure the user has to clear, and the run says so rather than carrying a
    branch for it.
    """

    @staticmethod
    def _context(
        *, source_holds: str = "", target_holds: str = "", target_installed: str = "pkg-a"
    ) -> tuple[JobContext, MagicMock, MagicMock]:
        return make_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-a\n", ""),
                "dpkg-query": CommandResult(0, "pkg-a\t1.0\n", ""),
                "apt-mark showhold": CommandResult(0, source_holds, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-a\n", ""),
                "db:Status-Status": installed_on_target(*(n for n in target_installed.split() if n)),
                "dpkg-query": CommandResult(0, "pkg-a\t1.0\n", ""),
                "apt-mark showhold": CommandResult(0, target_holds, ""),
            },
        )

    @pytest.mark.asyncio
    async def test_a_hold_the_target_records_without_the_package_ends_the_run(self) -> None:
        """B16 — Nomad holds `ghost` and does not have it: the run ends naming both, and says
        the hold has to be cleared before the next sync.
        """
        context, _source, target = self._context(target_holds="ghost\n")

        with pytest.raises(SyncAborted) as caught:
            await AptSyncJob(context).plan()

        assert "ghost" in str(caught.value)
        assert "target-host" in str(caught.value)
        assert "apt-mark unhold ghost" in str(caught.value)
        assert not any(call.kwargs.get("mutates") for call in target.run_command.call_args_list)

    @pytest.mark.asyncio
    async def test_a_hold_the_source_records_without_the_package_ends_the_run(self) -> None:
        """B17 — the same on Atlas, which the run would otherwise replicate onto Nomad."""
        context, _source, _target = self._context(source_holds="ghost\n")

        with pytest.raises(SyncAborted) as caught:
            await AptSyncJob(context).plan()

        assert "ghost" in str(caught.value)
        assert "source-host" in str(caught.value)

    @pytest.mark.asyncio
    async def test_a_hold_neither_machine_has_the_package_for_ends_the_run(self) -> None:
        """B18 — pure bookkeeping on one machine is still bookkeeping: the run ends."""
        context, _source, _target = self._context(target_holds="ghost\n", target_installed="pkg-a")

        with pytest.raises(SyncAborted):
            await AptSyncJob(context).plan()

    @pytest.mark.asyncio
    async def test_stray_holds_on_both_machines_are_all_named_once(self) -> None:
        """B55 — one ending covers both machines: naming only the first would have the user
        clear it, sync again, and only then learn of the second.
        """
        context, _source, _target = self._context(source_holds="phantom\n", target_holds="ghost\nwraith\n")

        with pytest.raises(SyncAborted) as caught:
            await AptSyncJob(context).plan()

        message = str(caught.value)
        assert "source-host: phantom — clear with `sudo apt-mark unhold phantom`" in message
        assert "target-host: ghost, wraith — clear with `sudo apt-mark unhold ghost wraith`" in message

    @pytest.mark.asyncio
    async def test_holds_that_name_installed_packages_let_the_run_proceed(self) -> None:
        """B19 — the ordinary case: both machines hold only packages they have, and planning
        finishes normally.
        """
        context, _source, _target = self._context(source_holds="pkg-a\n", target_holds="pkg-a\n")

        plan = await AptSyncJob(context).plan()

        assert not any(diff.item_id.startswith("apt:hold:") for diff in plan.diffs)

    @pytest.mark.asyncio
    async def test_a_machine_holding_nothing_is_never_asked_what_it_has_installed(self) -> None:
        """B51 — the check costs nothing on a run with no holds anywhere."""
        context, source, target = self._context()

        await AptSyncJob(context).plan()

        for mock in (source, target):
            assert not any("db:Status-Status" in cmd for cmd in all_calls(mock))


class TestValidate:
    @pytest.mark.asyncio
    async def test_all_checks_pass_returns_no_errors(self) -> None:
        # fuser exits 1 (not 0) when the lock file is NOT held (man fuser EXIT CODES) —
        # the "all clear" baseline, unlike every other check here where 0 means success.
        """K45, K70."""
        context, _source, _target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")}
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        assert errors == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("host", [Host.SOURCE, Host.TARGET])
    async def test_a_repository_apt_cannot_verify_refuses_the_run_naming_the_machine(self, host: Host) -> None:
        """K143, K144 — a fresh `apt-get update` that cannot verify a repository is a refusal on
        the machine that has it, quoting apt and giving the remedy."""
        broken = {
            "Dir::State::Lists": CommandResult(
                100,
                "Hit:1 http://archive.ubuntu.com/ubuntu noble InRelease\n",
                "W: GPG error: https://apt.releases.hashicorp.com noble InRelease: The following signatures "
                "couldn't be verified because the public key is not available: NO_PUBKEY FC9CA96ACA026560\n"
                "E: The repository 'https://apt.releases.hashicorp.com noble InRelease' is not signed.\n",
            )
        }
        lock_free = {"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")}
        context, _source, _target = make_context(
            source_responses=broken if host is Host.SOURCE else None,
            target_responses={**lock_free, **(broken if host is Host.TARGET else {})},
            dry_run=True,
        )

        errors = await AptSyncJob(context).validate()

        assert [error.host for error in errors] == [host]
        assert "NO_PUBKEY FC9CA96ACA026560" in errors[0].message
        assert "is not signed" in errors[0].message
        assert "Hit:1" not in errors[0].message
        assert "sudo apt-get update" in errors[0].message

    @pytest.mark.asyncio
    async def test_the_repository_check_leaves_the_machines_own_apt_state_alone(self) -> None:
        """K145 — apt's own update, into a throwaway directory, with the update hooks cleared,
        declared for `--confirm-each-command`, and one line."""
        context, source, target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")}
        )

        await AptSyncJob(context).validate()

        for machine in (source, target):
            (call,) = [c for c in machine.run_command.call_args_list if "apt-get update" in c.args[0]]
            command = call.args[0]
            assert '-o Dir::State::Lists="$check_dir/lists"' in command
            assert '-o Dir::Cache="$check_dir/cache"' in command
            assert "#clear APT::Update::Post-Invoke-Success;" in command
            assert 'rm --recursive --force -- "$check_dir"' in command
            assert "\n" not in command
            assert call.kwargs["mutates"]

    @pytest.mark.asyncio
    async def test_no_repository_check_where_sudo_is_missing(self) -> None:
        """K146."""
        context, source, _target = make_context(
            source_responses={"sudo --non-interactive true": CommandResult(1, "", "a password is required")},
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")},
        )

        await AptSyncJob(context).validate()

        assert not [c for c in source.run_command.call_args_list if "apt-get update" in c.args[0]]

    @pytest.mark.asyncio
    async def test_apt_mark_unavailable_yields_validation_error(self) -> None:
        """K44."""
        context, _source, _target = make_context(
            target_responses={"apt-mark --version": CommandResult(127, "", "not found")}
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        assert any(e.host is Host.TARGET and "apt-mark" in e.message for e in errors)

    @pytest.mark.asyncio
    async def test_apt_mark_unavailable_on_the_source_yields_validation_error(self) -> None:
        """K43 — the source's own copy of the check. The manual set is read there and nowhere
        else, so a source without `apt-mark` has nothing to say about what to sync — and the
        error has to name that machine, or the user goes looking on the wrong one.
        """
        context, _source, _target = make_context(
            source_responses={"apt-mark --version": CommandResult(127, "", "not found")},
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")},
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        assert [(e.host, "apt-mark" in e.message) for e in errors] == [(Host.SOURCE, True)]

    @pytest.mark.asyncio
    async def test_dpkg_lock_held_yields_distinct_validation_error(self) -> None:
        """K69."""
        context, _source, _target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(0, "1234", "")}
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        assert any("lock" in e.message.lower() for e in errors)

    @pytest.mark.asyncio
    async def test_the_lock_message_names_both_holders_asserts_neither_and_gives_the_remedy(self) -> None:
        """K120 — `fuser` reports that the lock is held, not who holds it. Naming one holder is
        a guess the user then has to disprove before they can act on it, and the two candidates
        need opposite responses from them: their own package command is theirs to finish, the
        system's automatic updates are theirs to wait out. So the message offers both, commits
        to neither, and ends on the one action that works for either.
        """
        context, _source, _target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(0, "1234", "")}
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        message = next(e.message for e in errors if "lock" in e.message.lower())
        assert "apt" in message and "graphical package manager" in message
        assert "automatic updates" in message
        assert "does not say which" in message
        assert "Wait for it to finish, then run the sync again." in message
        assert "unattended-upgrades" not in message

    @pytest.mark.asyncio
    async def test_a_held_lock_is_probed_once_and_never_waited_on(self) -> None:
        """K71 — `PKG-FR-APT-DPKG-LOCK` forbids waiting on the lock silently, so the refusal
        must be the run's whole response to it: one `fuser` probe, no second one, and no
        sleep between them. A retry loop would read as a hang to the user and would answer
        the review against a machine something else is still moving.
        """
        context, source, target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(0, "1234", "")}
        )
        job = AptSyncJob(context)

        with patch("asyncio.sleep", new_callable=AsyncMock) as slept:
            errors = await job.validate()

        assert any("lock" in e.message.lower() for e in errors)
        assert len([cmd for cmd in all_calls(target) if "fuser" in cmd]) == 1
        assert not any("sleep" in cmd for cmd in all_calls(source) + all_calls(target))
        slept.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_dry_run_still_refuses_to_start_while_the_lock_is_held(self) -> None:
        """K72 — a dry run reads the two machines to say what it WOULD do, and a machine
        another package operation is changing cannot answer that any more truthfully than it
        can be changed. Validation is a precondition, not part of the work `--dry-run`
        suppresses.
        """
        context, _source, _target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(0, "1234", "")},
            dry_run=True,
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        assert [(e.host, "lock" in e.message.lower()) for e in errors] == [(Host.TARGET, True)]

    @pytest.mark.asyncio
    async def test_source_without_passwordless_sudo_yields_validation_error(self) -> None:
        """K41, K46, K119 — Capturing /etc/apt state needs `sudo find` on the SOURCE.

        Without this check the capture degrades to empty digest maps and the sync
        reports success having replicated no repository state at all.
        """
        context, _source, _target = make_context(
            source_responses={"sudo --non-interactive true": CommandResult(1, "", "sudo: a password is required")},
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")},
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        assert any(e.host is Host.SOURCE and "sudo" in e.message for e in errors)

    @pytest.mark.asyncio
    async def test_target_without_passwordless_sudo_yields_validation_error_naming_the_binaries(self) -> None:
        """K42, K119 — The target error must carry the sudoers remediation, not just a diagnosis:
        every binary the job escalates for has to appear so the user can paste one
        working grant rather than discover the missing paths one failed run at a time.
        """
        context, _source, _target = make_context(
            target_responses={
                "sudo --non-interactive true": CommandResult(1, "", "sudo: a password is required"),
                "fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", ""),
            },
        )
        job = AptSyncJob(context)

        errors = await job.validate()

        target_sudo_errors = [e for e in errors if e.host is Host.TARGET and "sudo" in e.message]
        assert len(target_sudo_errors) == 1
        assert all(command in target_sudo_errors[0].message for command in TARGET_SUDO_COMMANDS)


class TestNoRunReachesSudoValidationDidNotClear:
    """`PKG-FR-SUDO-PRECONDITION`'s "rather than degrading", for this job.

    A missing grant does not announce itself here. `capture_dir_digests` wraps its scan in
    `if sudo test -d …`, so a `sudo` the machine refuses collapses the whole command to exit 0
    with no output — indistinguishable from `/etc/apt` genuinely holding nothing. The run
    would then replicate no repository configuration and report success. Nothing downstream
    can tell the two apart, which is why the only defence is that the run never starts: the
    grant the capture needs is a grant `validate()` established first, on the same machine.
    """

    @pytest.mark.asyncio
    async def test_every_machine_the_run_sudoes_on_is_one_validation_cleared(self) -> None:
        """K67 — the machines this job runs `sudo` on are machines its own `validate()`
        probed for passwordless sudo, so no reduced capture is reachable.

        Both halves are measured on the same job rather than read off the source: a run drives
        `execute()` and records who was asked to `sudo`, a second drives `validate()` and
        records who was cleared. Moving a `sudo` read onto a machine validation says nothing
        about fails this, which is the whole failure mode.
        """
        run_context, source, target = _repo_context(
            source_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(0, sha256_line("c1", "99conf"), ""),
            },
            target_responses={
                **_NO_PACKAGES,
                "test -f /etc/apt/apt.conf.d/99conf": CommandResult(1, "", ""),
                "sudo apt-get update": CommandResult(0, "", ""),
            },
        )
        job = AptSyncJob(run_context)
        install_reviewer(job, {"apt:config:99conf": Decision.APPLY})

        await job.execute()

        sudoed = {
            name
            for name, machine in (("source", source), ("target", target))
            if any("sudo " in cmd for cmd in all_calls(machine))
        }
        assert sudoed, "the run issued no sudo at all, so the comparison below proves nothing"

        validate_context, validate_source, validate_target = make_context(
            target_responses={"fuser /var/lib/dpkg/lock-frontend": CommandResult(1, "", "")}
        )
        assert await AptSyncJob(validate_context).validate() == []
        cleared = {
            name
            for name, machine in (("source", validate_source), ("target", validate_target))
            if "sudo --non-interactive true" in all_calls(machine)
        }

        assert sudoed <= cleared, (
            f"the run sudoes on {sorted(sudoed - cleared)}, which validation never probed:"
            f" a machine refusing the grant there yields a silently reduced capture"
        )


class TestTheDecisionStoreIsPerManager:
    """`PKG-FR-JOB-INDEPENDENCE`: no package job's behaviour may depend on whether another
    one is enabled — and the decision store is where the two could most easily be wired
    together, because every manager's file lives in the same directory under the same
    naming scheme.
    """

    @pytest.mark.asyncio
    async def test_apt_sync_alone_neither_reads_nor_rewrites_the_snap_decision_file(self) -> None:
        """K21 — `apt_sync` is the only job enabled and both machines carry a populated
        `snap.decisions.yaml`. A run that read it would be reading another manager's marks;
        one that rewrote it would drop the snap marks of a machine whose snap job is off.
        """
        snap_decisions = (
            "machine_specific:\n"
            '  "snap:alpha":\n'
            "    item_class: snap\n"
            '    label: "alpha"\n'
            "    reason: null\n"
            "    recorded_at: '2026-07-26T00:00:00Z'\n"
        )
        responses = {**_NO_PACKAGES, "snap.decisions.yaml": CommandResult(0, snap_decisions, "")}
        context, source, target = make_context(source_responses=responses, target_responses=responses)
        job = AptSyncJob(dataclasses.replace(context, enabled_sync_jobs={"apt_sync": True}))
        install_reviewer(job, {})

        await job.execute()

        commands = all_calls(source) + all_calls(target)
        assert not any("snap.decisions.yaml" in cmd for cmd in commands)
        # Both machines' apt files ARE consulted, so the negative above is about the
        # per-manager boundary and not about a run that touched no decision file at all.
        assert any("apt.decisions.yaml" in cmd for cmd in all_calls(source))
        assert any("apt.decisions.yaml" in cmd for cmd in all_calls(target))


class TestJobDiscovery:
    @pytest.mark.asyncio
    async def test_orchestrator_resolves_apt_sync_to_apt_sync_job(self) -> None:
        """K35."""
        config = MagicMock(spec=Configuration)
        config.logging = MagicMock()
        config.logging.file = 10
        config.logging.tui = 20
        config.logging.external = 30
        config.sync_jobs = {}
        config.job_configs = {}
        orchestrator = Orchestrator(target="target-host", config=config)

        job_class = orchestrator._resolve_sync_job_class("apt_sync")  # pyright: ignore[reportPrivateUsage]

        assert job_class is AptSyncJob


_POLICY_AVAILABLE = _policy_candidate("https://example.com")
_VENDOR_SOURCES = (
    "Types: deb\nURIs: https://vendor.example.com/apt/\nSuites: stable\n"
    "Components: main\nSigned-By: /etc/apt/keyrings/vendor.gpg\n"
)


class TestRepoRemovalWithheldWhileInUse:
    """`PKG-FR-REPO-DELETE` — a repository the target still gets software from is not a
    review item at all, rather than an item disclosing what its deletion would strand.

    Usage counts every package installed on the target plus the ones it marked
    machine-specific, minus this run's own removal candidates. A marked package is why the
    rule cannot be left to the user's judgement: `filter_inert` drops it from the target
    manifest, so it produces no `ItemDiff` in any run and nothing else in the review would
    connect it to the file about to go.
    """

    @staticmethod
    def _target_responses(
        *,
        source_files: dict[str, str],
        source_digests: str,
        key_digests: str = "",
        decisions: str,
        policy: str,
    ) -> dict[str, CommandResult]:
        """Target responses for a run whose `/etc/apt` state is entirely target-only.

        `_SOURCE_SCAN_CMD` is listed FIRST: `respond_to` matches by substring and first
        match wins, and the scan command contains `find /etc/apt/sources.list.d` too.
        """
        scan = "".join(_scan_line(name, content) for name, content in source_files.items())
        return {
            **_NO_PACKAGES,
            _SOURCE_SCAN_CMD: CommandResult(0, scan, ""),
            "find /etc/apt/sources.list.d": CommandResult(0, source_digests, ""),
            "find /etc/apt/keyrings": CommandResult(0, key_digests, ""),
            "apt.decisions.yaml": CommandResult(0, decisions, ""),
            "apt-cache policy": CommandResult(0, policy, ""),
            **{
                f"cat /etc/apt/sources.list.d/{name}": CommandResult(0, content, "")
                for name, content in source_files.items()
            },
        }

    @pytest.mark.asyncio
    async def test_a_repository_a_machine_specific_package_uses_is_not_raised_at_all(self) -> None:
        """C47, N14 — a repository feeding a package the target marked as its own is not raised
        as an item at all, rather than offered with a warning."""
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses=self._target_responses(
                source_files={"vendor.list": _VENDOR_LIST},
                source_digests=sha256_line("d1", "vendor.list"),
                decisions=decision_file("apt:package:vendor-tool"),
                policy=_policy_block("vendor-tool", "https://vendor.example.com/apt"),
            ),
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        assert "apt:source:vendor.list" not in {d.item_id for d in plan.diffs}

    @pytest.mark.asyncio
    async def test_a_repository_an_ordinary_target_package_uses_is_withheld_too(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """C48, C170 — usage is not only about marks: a package present on both machines is
        invisible to the review for a different reason (nothing about it differs) and still
        needs its repository. A file withheld from the review reaches the user nowhere else,
        so the log names it and what keeps it.
        """
        context, _source, _target = make_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
            },
            target_responses={
                **self._target_responses(
                    source_files={"vendor.list": _VENDOR_LIST},
                    source_digests=sha256_line("d1", "vendor.list"),
                    decisions="machine_specific: {}\n",
                    policy=_policy_block("vendor-tool", "https://vendor.example.com/apt"),
                ),
                "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
            },
        )
        job = AptSyncJob(context)

        with caplog.at_level(1):
            plan = await job.plan()

        assert "apt:source:vendor.list" not in {d.item_id for d in plan.diffs}
        assert (
            "keeping repository vendor.list: target-host still installs vendor-tool from it, "
            "so its deletion is not offered" in caplog.text
        )

    @pytest.mark.asyncio
    async def test_a_repository_only_an_automatic_package_uses_is_withheld(self) -> None:
        """C49 — counting the manual set alone offered this file for deletion. Nothing here takes
        `auto-dep` away with it — `remove_args` runs `apt-get remove`, never `autoremove` —
        and a manual package the user keeps can require it, so deleting its only repository
        strands an installed package.
        """
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses={
                **self._target_responses(
                    source_files={"vendor.list": _VENDOR_LIST},
                    source_digests=sha256_line("d1", "vendor.list"),
                    decisions="machine_specific: {}\n",
                    policy=_policy_block("auto-dep", "https://vendor.example.com/apt"),
                ),
                "db:Status-Status": installed_on_target("auto-dep"),
            },
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        assert "apt:source:vendor.list" not in {d.item_id for d in plan.diffs}

    @pytest.mark.asyncio
    async def test_a_repository_only_this_runs_removals_use_is_offered(self) -> None:
        """N13 — Removing a repository together with the packages it feeds is the legitimate case
        the withholding rule must not swallow, so usage is counted after this run's own
        removal candidates.
        """
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses={
                **self._target_responses(
                    source_files={"vendor.list": _VENDOR_LIST},
                    source_digests=sha256_line("d1", "vendor.list"),
                    decisions="machine_specific: {}\n",
                    policy=_policy_block("vendor-tool", "https://vendor.example.com/apt"),
                ),
                "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
            },
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        by_id = {d.item_id: d for d in plan.diffs}
        assert by_id["apt:package:vendor-tool"].action == DiffAction.REMOVE
        assert by_id["apt:source:vendor.list"].action == DiffAction.REMOVE

    @staticmethod
    def _one_removal_context(*, decisions: dict[str, Decision]) -> tuple[AptSyncJob, MagicMock, CountingReviewer]:
        """`vendor.list` on the target only, feeding exactly one target package the source
        does not have — so this run proposes to remove `vendor-tool` AND, once that removal
        is approved, offers the repository it is the last user of.
        """
        target_responses = {
            **TestRepoRemovalWithheldWhileInUse._target_responses(
                source_files={"vendor.list": _VENDOR_LIST},
                source_digests=sha256_line("d1", "vendor.list"),
                decisions="machine_specific: {}\n",
                policy=_policy_block("vendor-tool", "https://vendor.example.com/apt"),
            ),
            "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
            "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
        }
        context, _source, target = _repo_context(source_responses=_NO_PACKAGES, target_responses=target_responses)
        job = AptSyncJob(context)
        reviewer = CountingReviewer(decisions)
        job.context = dataclasses.replace(job.context, reviewer=reviewer)
        return job, target, reviewer

    @pytest.mark.asyncio
    async def test_a_repository_goes_with_the_removal_the_user_approved(self) -> None:
        """C50, N13 — removing a repository together with the packages it feeds is the case the
        withholding rule must not swallow: the removal is approved in the first round, so the
        second offers the file, and by the time it goes nothing on the target installs from it.
        """
        job, target, reviewer = self._one_removal_context(
            decisions={"apt:source:vendor.list": Decision.APPLY, "apt:package:vendor-tool": Decision.APPLY}
        )

        await job.execute()

        assert "apt:source:vendor.list" in {entry.item_id for group in reviewer.calls[1] for entry in group.entries}
        assert "sudo rm --force /etc/apt/sources.list.d/vendor.list" in all_calls(target)
        assert any("apt-get remove" in c and "vendor-tool" in c and "--dry-run" not in c for c in all_calls(target))

    @pytest.mark.asyncio
    async def test_a_repository_whose_packages_removal_was_declined_is_not_deleted(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """C172, N12 — the count the article asks for: `vendor-tool`'s removal is declined, so
        it stays on the target and something still installs from the file. The deletion is
        never put to the user at all — the second round is built out of the answers the first
        one returned — and the log says what keeps the file.
        """
        job, target, reviewer = self._one_removal_context(decisions={"apt:source:vendor.list": Decision.APPLY})

        with caplog.at_level(1):
            await job.execute()

        assert "apt:source:vendor.list" not in {
            entry.item_id for rounds in reviewer.calls for group in rounds for entry in group.entries
        }
        assert "sudo rm --force /etc/apt/sources.list.d/vendor.list" not in all_calls(target)
        assert not any("apt-get remove" in c for c in all_calls(target))
        assert (
            "keeping repository vendor.list: target-host still installs vendor-tool from it, "
            "so its deletion is not offered" in caplog.text
        )

    @pytest.mark.asyncio
    async def test_a_removal_withdrawn_on_the_same_screens_takes_the_deletion_with_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """C176 — the one path the plan-time count cannot cover, and the only thing that still
        reaches `AptSyncJob._withhold_repositories_still_in_use`.

        `vendor-tool` is `vendor.list`'s last user and its removal is approved in the first
        round, so the second round offers the deletion. That same round carries a collateral
        question the first round's mark on `hand-tool` brought into being, and keeping
        `hand-tool` withdraws the very removal the deletion was counted against — moments
        after it was counted. The file must stay: nothing on the machine changed, so the
        approval is taken back and logged rather than applied.
        """
        target_responses = {
            **self._target_responses(
                source_files={"vendor.list": _VENDOR_LIST},
                source_digests=sha256_line("d1", "vendor.list"),
                decisions="machine_specific: {}\n",
                policy=(
                    _policy_block("vendor-tool", "https://vendor.example.com/apt")
                    + _policy_block("hand-tool", "http://ftp.belnet.be/ubuntu")
                ),
            ),
            "apt-mark showmanual": CommandResult(0, "vendor-tool\nhand-tool\n", ""),
            "dpkg-query": CommandResult(0, "vendor-tool\t1.0\nhand-tool\t1.0\n", ""),
            # Removing `vendor-tool` takes `hand-tool` with it. Invisible at plan time:
            # both are removal candidates there and so both are exempt from their own batch.
            "apt-get --dry-run remove": CommandResult(0, "Remv vendor-tool [1.0]\nRemv hand-tool [1.0]\n", ""),
        }
        context, _source, target = _repo_context(source_responses=_NO_PACKAGES, target_responses=target_responses)
        job = AptSyncJob(context)
        reviewer = CountingReviewer(
            {
                "apt:package:vendor-tool": Decision.APPLY,
                "apt:package:hand-tool": Decision.SKIP_ALWAYS,
                "apt:source:vendor.list": Decision.APPLY,
            }
        )
        job.context = dataclasses.replace(job.context, reviewer=reviewer)

        with caplog.at_level(1):
            await job.execute()

        second_round = {entry.item_id for group in reviewer.calls[1] for entry in group.entries}
        assert "apt:source:vendor.list" in second_round, "the count that raised it still held when it was offered"
        assert any(item_id.startswith("apt:collateral:") for item_id in second_round)
        assert "sudo rm --force /etc/apt/sources.list.d/vendor.list" not in all_calls(target)
        assert not any("apt-get remove" in cmd and "--dry-run" not in cmd for cmd in all_calls(target))
        assert (
            "keeping repository vendor.list: target-host still installs vendor-tool from it, "
            "so its approved deletion is not applied" in caplog.text
        )

    @pytest.mark.asyncio
    async def test_the_machine_specific_package_itself_still_produces_no_diff(self) -> None:
        """C52 — the inertness this detail exists to compensate for must not regress: naming
        the package in a removal's detail is NOT the same as re-proposing it (`PKG-FR-MACHINE-SPECIFIC`).
        """
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses={
                **self._target_responses(
                    source_files={"vendor.list": _VENDOR_LIST},
                    source_digests=sha256_line("d1", "vendor.list"),
                    decisions=decision_file("apt:package:vendor-tool"),
                    policy=_policy_block("vendor-tool", "https://vendor.example.com/apt"),
                ),
                "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
            },
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        assert "apt:package:vendor-tool" not in {d.item_id for d in plan.diffs}

    @pytest.mark.asyncio
    async def test_deb822_uris_match_the_policy_origin_despite_the_trailing_slash(self) -> None:
        """A20, C51 — a `.sources` file writes `URIs: https://.../apt/` while `apt-cache policy`
        prints the origin without the trailing slash. Verbatim comparison would find no
        link at all, and every repository written the first way would be offered for
        deletion with its packages still installed from it.
        """
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses=self._target_responses(
                source_files={"vendor.sources": _VENDOR_SOURCES},
                source_digests=sha256_line("d1", "vendor.sources"),
                decisions=decision_file("apt:package:vendor-tool"),
                policy=_policy_block("vendor-tool", "https://vendor.example.com/apt"),
            ),
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        assert "apt:source:vendor.sources" not in {d.item_id for d in plan.diffs}

    @pytest.mark.asyncio
    async def test_a_repository_nothing_installs_from_is_offered_with_its_urls(self) -> None:
        """C43, H58 — `other-tool` is machine-specific but was installed from a local `.deb`, so its
        only origin is dpkg's own record: nothing uses the repository, so it is offered —
        and the URLs are the whole detail.
        """
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses=self._target_responses(
                source_files={"vendor.list": _VENDOR_LIST},
                source_digests=sha256_line("d1", "vendor.list"),
                decisions=decision_file("apt:package:other-tool"),
                policy=_policy_block("other-tool", None),
            ),
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        diff = next(d for d in plan.diffs if d.item_id == "apt:source:vendor.list")
        assert diff.action == DiffAction.REMOVE
        assert diff.detail == "target-host would stop getting software from https://vendor.example.com/apt"

    @pytest.mark.asyncio
    async def test_detail_reaches_the_user_through_the_review_entry(self) -> None:
        """C44 — the plan's `ItemDiff` is not what the user reads — `ReviewGroup`/`ReviewEntry`
        is. The removal lands in its own unticked removal group carrying the same text.
        """
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses=self._target_responses(
                source_files={"vendor.list": _VENDOR_LIST},
                source_digests=sha256_line("d1", "vendor.list"),
                decisions=decision_file("apt:package:other-tool"),
                policy=_policy_block("other-tool", None),
            ),
        )
        job = AptSyncJob(context)

        groups = await reviewed_groups(job)

        group = next(g for g in groups if g.action in _REMOVAL_ACTIONS)
        entry = next(e for e in group.entries if e.item_id == "apt:source:vendor.list")
        assert entry.detail is not None and "https://vendor.example.com/apt" in entry.detail

    @pytest.mark.asyncio
    async def test_one_apt_cache_policy_call_regardless_of_package_count(self) -> None:
        """C53 — the phase-wide batching rule: origins for every counted package come from ONE
        `apt-cache policy` run, never one per package.
        """
        names = [f"vendor-tool-{i}" for i in range(12)]
        context, _source, target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses=self._target_responses(
                source_files={"vendor.list": _VENDOR_LIST},
                source_digests=sha256_line("d1", "vendor.list"),
                decisions=decision_file(*(f"apt:package:{name}" for name in names)),
                policy="".join(_policy_block(name, "https://vendor.example.com/apt") for name in names),
            ),
        )
        job = AptSyncJob(context)

        plan = await job.plan()

        policy_calls = [cmd for cmd in all_calls(target) if "apt-cache policy" in cmd]
        assert len(policy_calls) == 1
        assert all(name in policy_calls[0] for name in names)
        assert "apt:source:vendor.list" not in {d.item_id for d in plan.diffs}

    @pytest.mark.asyncio
    async def test_no_policy_call_when_nothing_is_offered_for_removal(self) -> None:
        """C54 — nothing extra on the target: the run does not pay for the `apt-cache policy`
        origin lookup. Machine-specific packages exist, so only the removal gate can be
        what stops it.

        The source-file SCAN is not gated the same way and is expected here: which keyrings
        the target's repositories point at is what keeps keys correct on every run, not
        only on a run that offers a removal.
        """
        context, _source, target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses={
                # The target holds a package, so the manifest/origin call (A76) DOES run —
                # which is what makes the absence below about the usage probe rather than
                # about a machine with nothing to ask.
                "apt-mark showmanual": CommandResult(0, "curl\n", ""),
                "dpkg-query": CommandResult(0, "curl\t8.0\n", ""),
                "apt.decisions.yaml": CommandResult(0, decision_file("apt:package:vendor-tool"), ""),
            },
        )
        job = AptSyncJob(context)

        await job.plan()

        commands = all_calls(target)
        assert len([cmd for cmd in commands if "apt-cache policy" in cmd]) == 1
        assert sum(1 for cmd in commands if _SOURCE_SCAN_CMD in cmd) == 1


_CURL_PIN_FILE = "Package: curl\nPin: version 8.0\nPin-Priority: 1001\n"
_VENDOR_PIN = "Package: *\nPin: origin vendor.example.com\nPin-Priority: 900\n"
_PIN_STANZA_SCAN_CMD = "-exec awk '/^Package:/"
_CURL_PIN_STANZAS = "/etc/apt/preferences.d/curl-pin\tPackage: curl\n"


def _pinned_target_only_package_context(
    **extra_decisions: Decision,
) -> tuple[AptSyncJob, MagicMock, CountingReviewer]:
    """`curl` exists only on the TARGET, and the target's `preferences.d/curl-pin` names it.
    This is the exact shape the retired echo made unremovable and unsilenceable.

    The target answers BOTH `preferences.d` reads — the digest listing this code issues and
    the `Package:` stanza scan it no longer does — and the stanza scan empties once the pin
    file is actually deleted. Answering only the read the current code makes would let an
    implementation that still consults the stanzas pass these tests by accident.
    """
    responses = {
        "echo $HOME": CommandResult(0, "/home/target-user", ""),
        "apt-mark showmanual": CommandResult(0, "curl\n", ""),
        "dpkg-query": CommandResult(0, "curl\t8.0\n", ""),
        _PIN_DIGEST_CMD: CommandResult(0, sha256_line("p1", "curl-pin"), ""),
        "cat /etc/apt/preferences.d/curl-pin": CommandResult(0, _CURL_PIN_FILE, ""),
        "apt-get --dry-run remove --assume-yes curl": CommandResult(0, "Remv curl [8.0]\n", ""),
    }
    state = {"pin_deleted": False}

    def _target(cmd: str, **_: object) -> CommandResult:
        if cmd.startswith("sudo rm --force") and "curl-pin" in cmd:
            state["pin_deleted"] = True
        if _PIN_STANZA_SCAN_CMD in cmd:
            return CommandResult(0, "" if state["pin_deleted"] else _CURL_PIN_STANZAS, "")
        for pattern, result in responses.items():
            if pattern in cmd:
                return result
        return CommandResult(0, "", "")

    context, _source, target = _repo_context(target_side_effect=_target)
    job = AptSyncJob(context)
    reviewer = CountingReviewer({"apt:package:curl": Decision.APPLY, **extra_decisions})
    job.context = dataclasses.replace(job.context, reviewer=reviewer)
    return job, target, reviewer


class TestARepositoryWrittenForAnInstallThatFailed:
    """`PKG-FR-REPO-STRANDED` is about an install the USER withdrew, and says nothing about
    one that was attempted and failed — which is why `DerivedWrites.stranded()` is keyed on
    the declined set alone.
    """

    @pytest.mark.asyncio
    async def test_the_repository_stays_and_the_run_owes_no_line_about_it(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """C70 — `foo.sources` lands, then `pkg-a`'s own `apt-get install` fails. Rolling the
        file back would undo a write nobody asked to undo, and the failure the run already
        reports names the package the file was written for — so the file stays, and the
        stranded line the declined case owes is not owed here.
        """
        context, _source, target = _repo_context(source_responses=foo_source_responses())
        target.run_command = AsyncMock(
            side_effect=foo_target_side_effect(
                {"apt-get install --assume-yes": CommandResult(100, "", "E: Unable to fetch some archives")}
            )
        )
        job = AptSyncJob(context)
        install_reviewer(job, {"apt:package:pkg-a": Decision.APPLY})

        with caplog.at_level(1), pytest.raises(PackageItemFailures) as exc_info:
            await job.execute()

        assert [diff.item_id for diff, _ in exc_info.value.failures] == ["apt:package:pkg-a"]
        commands = all_calls(target)
        assert any(cmd.endswith("/etc/apt/sources.list.d/foo.sources") for cmd in commands if "sudo install" in cmd)
        assert not any(cmd.startswith("sudo rm --force") and "foo.sources" in cmd for cmd in commands)
        assert not any("stays on target-host" in record.message for record in caplog.records)


class TestAPinNeverSpeaksForAPackage:
    """The defect `PKG-FR-APT-ORIGIN-DIFF` closes: a package present only on the target and named by
    any pin stanza produced a `REPORT_ONLY` echo instead of its own removal diff — so it
    could neither be removed nor marked machine-specific, and came back every run.
    """

    @pytest.mark.asyncio
    async def test_a_target_only_package_named_by_a_pin_is_offered_for_removal(self) -> None:
        """C117 — the pin says nothing about the package: it is an ordinary removal item."""
        job, _target, _reviewer = _pinned_target_only_package_context()

        plan = await job.plan()

        curl = next(d for d in plan.diffs if d.item_id == "apt:package:curl")
        assert (curl.diff_class, curl.action) == (DiffClass.EXTRA_ON_TARGET, DiffAction.REMOVE)

    @pytest.mark.asyncio
    async def test_the_removal_reaches_the_user_as_an_actionable_review_entry(self) -> None:
        """C117 — `REPORT_ONLY` was the whole problem: it is shown but carries no verb, so it can
        be neither applied nor recorded skip-always.
        """
        job, _target, reviewer = _pinned_target_only_package_context()

        await job.execute()

        assert "apt:package:curl" in actionable_entry_ids(reviewer.calls[0])

    @pytest.mark.asyncio
    async def test_approving_it_actually_removes_the_package(self) -> None:
        """C117 — and approving it really removes it."""
        job, target, _reviewer = _pinned_target_only_package_context()

        await job.execute()

        assert any(c.startswith("sudo DEBIAN") and "apt-get remove" in c and "curl" in c for c in all_calls(target))

    @pytest.mark.asyncio
    async def test_no_command_asks_the_target_which_packages_its_pins_name(self) -> None:
        """C118 — the stanza scan is gone with the echo. A pin file still travels as a FILE — its
        digest is captured — but nothing parses package names out of it any more.
        """
        job, target, _reviewer = _pinned_target_only_package_context()

        await job.execute()

        assert not any("/^Package:/" in cmd for cmd in all_calls(target))
        assert any(_PIN_DIGEST_CMD in cmd for cmd in all_calls(target))


class TestTwoAnswerRemovals:
    """Rulings 5 and 12: a repository or pin the source no longer has is still reviewed —
    nothing derives a deletion — but with two answers, on its own screen, and with no
    machine-local registry behind it.
    """

    @staticmethod
    def _target_only_repo_state() -> tuple[JobContext, MagicMock, MagicMock]:
        """A target carrying one repository and one pin the source does not have, plus an
        apt-config file that must NOT be swept into the same shape (ruling 11)."""
        return make_context(
            source_responses=_NO_PACKAGES,
            target_responses={
                **_NO_PACKAGES,
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d9", "vendor.list"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                _PIN_DIGEST_CMD: CommandResult(0, sha256_line("p9", "vendor-pin"), ""),
                "cat /etc/apt/preferences.d/vendor-pin": CommandResult(0, _VENDOR_PIN, ""),
                "find /etc/apt/apt.conf.d": CommandResult(0, sha256_line("c9", "99extra"), ""),
            },
        )

    @pytest.mark.asyncio
    async def test_repository_and_pin_removals_get_two_separate_two_answer_screens(self) -> None:
        """C110, C122 — one sentinel, two groups: `_build_review_groups` keys on the item class, so a
        repository deletion and a pin deletion never share a list. Apt config keeps the
        ordinary action value and therefore the ordinary three-way path.
        """
        context, _source, _target = self._target_only_repo_state()

        groups = await reviewed_groups(AptSyncJob(context))

        by_action = {(group.action, group.entries[0].item_id.split(":")[1]): group for group in groups}
        assert (REPO_REMOVAL_REVIEW_ACTION, "source") in by_action
        assert (REPO_REMOVAL_REVIEW_ACTION, "pin") in by_action
        # Both read "remove" in the decision column; what is being removed is the group
        # title's job, which is why the two classes still get two screens.
        assert by_action[(REPO_REMOVAL_REVIEW_ACTION, "source")].entries[0].action_label == "remove"
        assert by_action[(REPO_REMOVAL_REVIEW_ACTION, "pin")].entries[0].action_label == "remove"
        assert "repositories" in by_action[(REPO_REMOVAL_REVIEW_ACTION, "source")].title
        assert "pin files" in by_action[(REPO_REMOVAL_REVIEW_ACTION, "pin")].title
        # Ruling 11: the config file is an ordinary removal, in an ordinary group.
        assert (DiffAction.REMOVE.value, "config") in by_action

    @pytest.mark.asyncio
    async def test_each_two_answer_screen_is_titled_in_correct_english(self) -> None:
        """C57, C110 — the title names the plural of the OBJECT, not a verb phrase with an `s` glued on
        the end — "repositorys" is what the latter produces — says which manager's
        repositories inside the sentence (#228), where a trailing "(apt)" read as a tag, and
        names the machine the files come off (#276).
        """
        context, _source, _target = self._target_only_repo_state()

        groups = await reviewed_groups(AptSyncJob(context))

        titles = {group.title for group in groups if group.action == REPO_REMOVAL_REVIEW_ACTION}
        assert titles == {
            "Delete apt repositories from target-host?",
            "Delete apt pin files from target-host?",
        }

    @pytest.mark.asyncio
    async def test_a_pin_offered_for_deletion_carries_its_whole_content(self) -> None:
        """C111, H59 — a pin filename says nothing about which vendor it favours or by how much, and the
        filename is all a decision row can show. The file itself is what the answer needs.
        """
        context, _source, target = self._target_only_repo_state()

        groups = await reviewed_groups(AptSyncJob(context))

        pins = next(
            group
            for group in groups
            if group.action == REPO_REMOVAL_REVIEW_ACTION and group.entries[0].item_id.startswith("apt:pin:")
        )
        assert pins.entries[0].content == _VENDOR_PIN
        assert "sudo cat /etc/apt/preferences.d/vendor-pin" in all_calls(target)

    @pytest.mark.asyncio
    async def test_a_pin_read_that_did_not_answer_fails_the_job(self) -> None:
        """C113 — ADR-022: silence from `cat` is not an empty pin file. An empty block on a deletion
        screen is an approval given off nothing at all."""
        context, _source, target = self._target_only_repo_state()
        target.run_command.side_effect = respond_to(
            {
                **_NO_PACKAGES,
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d9", "vendor.list"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                _PIN_DIGEST_CMD: CommandResult(0, sha256_line("p9", "vendor-pin"), ""),
                "cat /etc/apt/preferences.d/vendor-pin": CommandResult(1, "", "cat: Permission denied"),
                "find /etc/apt/apt.conf.d": CommandResult(0, sha256_line("c9", "99extra"), ""),
            }
        )

        with pytest.raises(ProbeFailed, match=re.escape("cat /etc/apt/preferences.d/vendor-pin")):
            await AptSyncJob(context).plan()

    @pytest.mark.asyncio
    async def test_a_repository_offered_for_deletion_carries_no_content_block(self) -> None:
        """C58 — its URLs are in the detail line; a second whole-file block would be the same fact
        twice, and a `.sources` body is mostly fields the user is not deciding on."""
        context, _source, _target = self._target_only_repo_state()

        groups = await reviewed_groups(AptSyncJob(context))

        repos = next(
            group
            for group in groups
            if group.action == REPO_REMOVAL_REVIEW_ACTION and group.entries[0].item_id.startswith("apt:source:")
        )
        assert repos.entries[0].content is None
        assert repos.entries[0].detail == (
            "target-host would stop getting software from https://vendor.example.com/apt"
        )

    @pytest.mark.asyncio
    async def test_a_two_answer_group_is_unticked_and_never_offered_permanence(self) -> None:
        """C57, C112, H137 — both halves of the sentinel's contract, read off the real groups this job builds
        rather than a hand-made one: unticked because it is a removal direction, never
        promoted because it is not promotable.
        """
        context, _source, _target = self._target_only_repo_state()

        groups = await reviewed_groups(AptSyncJob(context))

        two_answer = [group for group in groups if group.action == REPO_REMOVAL_REVIEW_ACTION]
        assert len(two_answer) == 2, "the repository and the pin deletion each need their own screen"
        for group in two_answer:
            assert _is_removal_direction(group.action)
            assert not _is_promotable_group(group.action)

    @pytest.mark.asyncio
    async def test_approving_a_pin_removal_deletes_the_file(self) -> None:
        """C114 — the answer that acts still acts: two answers, not one."""
        context, _source, target = _repo_context(
            target_responses={
                **_NO_PACKAGES,
                _PIN_DIGEST_CMD: CommandResult(0, sha256_line("p9", "vendor-pin"), ""),
            }
        )
        job = AptSyncJob(context)
        install_reviewer(job, {"apt:pin:vendor-pin": Decision.APPLY})

        await job.execute()

        removals = [c for c in all_calls(target) if c.startswith("sudo rm --force")]
        assert removals == ["sudo rm --force /etc/apt/preferences.d/vendor-pin"]

    @pytest.mark.asyncio
    async def test_a_declined_pin_deletion_is_offered_again_on_the_next_run(self) -> None:
        """C119 — the two-answer screen has no permanent answer, so a pin the user wants on
        the target only is impossible: declining records nothing, and a second run over the
        same two machines offers it again.
        """
        responses = {
            **_NO_PACKAGES,
            _PIN_DIGEST_CMD: CommandResult(0, sha256_line("p9", "vendor-pin"), ""),
            "cat /etc/apt/preferences.d/vendor-pin": CommandResult(0, _VENDOR_PIN, ""),
        }
        context, _source, target = _repo_context(target_responses=responses)
        first = AptSyncJob(context)
        install_reviewer(first, {})

        await first.execute()

        assert not any("mv --force" in cmd and "apt.decisions" in cmd for cmd in all_calls(target))
        assert not any(cmd.startswith("sudo rm --force") for cmd in all_calls(target))

        context, _source, _target = _repo_context(target_responses=responses)
        second_plan = await AptSyncJob(context).plan()

        assert "apt:pin:vendor-pin" in {diff.item_id for diff in second_plan.diffs}

    @pytest.mark.asyncio
    async def test_the_repository_goes_before_the_pin_that_prefers_it(self) -> None:
        """C60 — deletion order is the reverse of the write order (§3.3 step 5): a pin naming an
        origin apt no longer has is a worse intermediate state than a repository nothing
        prefers.
        """
        context, _source, target = _repo_context(
            target_responses={
                **_NO_PACKAGES,
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d9", "vendor.list"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                _PIN_DIGEST_CMD: CommandResult(0, sha256_line("p9", "vendor-pin"), ""),
            }
        )
        job = AptSyncJob(context)
        install_reviewer(job, {"apt:source:vendor.list": Decision.APPLY, "apt:pin:vendor-pin": Decision.APPLY})

        await job.execute()

        removals = [c for c in all_calls(target) if c.startswith("sudo rm --force") and "/etc/apt/" in c]
        assert removals == [
            "sudo rm --force /etc/apt/sources.list.d/vendor.list",
            "sudo rm --force /etc/apt/preferences.d/vendor-pin",
        ]


class TestAptConfigVocabulary:
    """Ruling 11's other half: `/etc/apt/apt.conf.d` is the one reviewed class that is not
    a package, so every one of its three directions needs its own verb AND its own noun.
    Without both, a config file is announced as "Install/Change/Remove apt packages".
    """

    @staticmethod
    def _all_three_directions() -> JobContext:
        """C120, C121, C122 — one apt-config file per direction: `10add` only on the source, `20update` on
        both with different bytes, `30delete` only on the target."""
        context, _source, _target = make_context(
            source_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(
                    0, sha256_line("a1", "10add") + sha256_line("u-new", "20update"), ""
                ),
            },
            target_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(
                    0, sha256_line("u-old", "20update") + sha256_line("d1", "30delete"), ""
                ),
            },
        )
        return context

    @pytest.mark.asyncio
    async def test_each_direction_names_the_config_file_not_a_package(self) -> None:
        """C120."""
        context = self._all_three_directions()

        plan = await AptSyncJob(context).plan()

        by_action = {group.action: group for group in plan.groups if group.entries[0].item_id.startswith("apt:config")}
        assert [(group.title, group.entries[0].action_label) for _action, group in sorted(by_action.items())] == [
            ("Update apt configuration files on target-host?", "update"),
            ("Add apt configuration files on target-host?", "add"),
            ("Delete apt configuration files from target-host?", "delete"),
        ]

    @pytest.mark.asyncio
    async def test_no_apt_config_group_claims_to_be_about_packages(self) -> None:
        """C123, H85 — the measured defect, pinned so it cannot come back through the fallback verb."""
        context = self._all_three_directions()

        plan = await AptSyncJob(context).plan()

        config_groups = [group for group in plan.groups if group.entries[0].item_id.startswith("apt:config")]
        assert len(config_groups) == 3
        assert not any("packages" in group.title for group in config_groups)

    @pytest.mark.asyncio
    async def test_each_row_carries_the_file_not_its_digest(self) -> None:
        """C192 — `PKG-FR-APTCONF`: an update carries both machines' bodies (target first) for
        the diff, an add the source's body, a delete the target's; no row's detail is a digest."""
        context, _source, _target = make_context(
            source_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(
                    0, sha256_line("a1", "10add") + sha256_line("u-new", "20update"), ""
                ),
                "cat /etc/apt/apt.conf.d/10add": CommandResult(0, "added on source\n", ""),
                "cat /etc/apt/apt.conf.d/20update": CommandResult(0, "new on source\n", ""),
            },
            target_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(
                    0, sha256_line("u-old", "20update") + sha256_line("d1", "30delete"), ""
                ),
                "cat /etc/apt/apt.conf.d/20update": CommandResult(0, "old on target\n", ""),
                "cat /etc/apt/apt.conf.d/30delete": CommandResult(0, "only on target\n", ""),
            },
        )

        plan = await AptSyncJob(context).plan()

        entries = {
            entry.item_id: entry
            for group in plan.groups
            for entry in group.entries
            if entry.item_id.startswith("apt:config")
        }
        assert entries["apt:config:20update"].versions == ("old on target\n", "new on source\n")
        assert entries["apt:config:10add"].content == "added on source\n"
        assert entries["apt:config:30delete"].content == "only on target\n"
        assert all(entry.detail is None for entry in entries.values())

    @pytest.mark.asyncio
    async def test_a_body_that_cannot_be_read_fails_the_plan(self) -> None:
        """C193 — an empty pane would be a diff nobody could read, approved as if read
        (ADR-022)."""
        context, _source, _target = make_context(
            source_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(0, sha256_line("a1", "10add"), ""),
                "cat /etc/apt/apt.conf.d/10add": CommandResult(1, "", "cat: Permission denied"),
            },
            target_responses={**_NO_PACKAGES, "find /etc/apt/apt.conf.d": CommandResult(0, "", "")},
        )

        with pytest.raises(ProbeFailed, match="Permission denied"):
            await AptSyncJob(context).plan()


# Two real SHA-256 strings, so an assertion that no digest reaches a screen cannot pass on a
# fixture whose "digests" are short words no review line would look wrong carrying.
_CONF_SOURCE_DIGEST = "b1a4ab589bbdcbc5bad9efac95f1b953c12451edbbc2882ef6e5aeb53003d038"
_CONF_TARGET_DIGEST = "44a9572816592bff7858122ec224d8e7e53c198035faca54c94b1fed9ab02c98"
_CONF_SHARED_DIGEST = "9f2c0a6f7d1b4e3a8c5d6e7f8091a2b3c4d5e6f708192a3b4c5d6e7f80912a3b"
_CONF_SOURCE_BODY = 'APT::Install-Recommends "false";\n'
_CONF_TARGET_BODY = 'APT::Install-Recommends "true";\n'
_SHA256_RUN = re.compile(r"\b[0-9a-f]{64}\b")


class TestAptConfigEvidence:
    """#277: an `apt.conf.d` file both machines hold with different content is decided from
    the two file BODIES. The digest stays the comparison and never reaches the user, who
    cannot tell two of them apart and whose answer here can be recorded for good.
    """

    @staticmethod
    def _four_files() -> tuple[JobContext, MagicMock, MagicMock]:
        """One file per case: `10add` on the source only, `20update` on both and differing,
        `30delete` on the target only, `50same` on both and identical."""
        return make_context(
            source_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(
                    0,
                    sha256_line("a1", "10add")
                    + sha256_line(_CONF_SOURCE_DIGEST, "20update")
                    + sha256_line(_CONF_SHARED_DIGEST, "50same"),
                    "",
                ),
                "cat /etc/apt/apt.conf.d/20update": CommandResult(0, _CONF_SOURCE_BODY, ""),
            },
            target_responses={
                **_NO_PACKAGES,
                "find /etc/apt/apt.conf.d": CommandResult(
                    0,
                    sha256_line(_CONF_TARGET_DIGEST, "20update")
                    + sha256_line("d1", "30delete")
                    + sha256_line(_CONF_SHARED_DIGEST, "50same"),
                    "",
                ),
                "cat /etc/apt/apt.conf.d/20update": CommandResult(0, _CONF_TARGET_BODY, ""),
            },
        )

    @pytest.mark.asyncio
    async def test_the_overwrite_row_carries_both_whole_bodies_target_first(self) -> None:
        """C179 — the review's diff reads `ReviewEntry.versions` as
        `(what the target has now, what would replace it)`."""
        context, _source, _target = self._four_files()

        plan = await AptSyncJob(context).plan()

        change = next(
            group
            for group in plan.groups
            if group.action == "change" and group.entries[0].item_id.startswith("apt:config")
        )
        assert [entry.versions for entry in change.entries] == [(_CONF_TARGET_BODY, _CONF_SOURCE_BODY)]

    @pytest.mark.asyncio
    async def test_no_digest_reaches_any_review_screen(self) -> None:
        """C180 — the measured defect: two SHA-256 strings were the whole evidence for an
        overwrite nobody could judge. Asserted over every string every screen prints, not
        only the one row, so the digest cannot come back through a detail line or a title.
        """
        context, _source, _target = self._four_files()

        plan = await AptSyncJob(context).plan()

        printed = " ".join(
            text
            for group in plan.groups
            for entry in group.entries
            for text in (group.title, group.note or "", entry.label, entry.detail or "", *(entry.versions or ()))
        )
        assert _CONF_SOURCE_DIGEST not in printed
        assert _CONF_TARGET_DIGEST not in printed
        assert _SHA256_RUN.search(printed) is None

    @pytest.mark.asyncio
    async def test_the_bodies_are_read_only_for_a_file_the_review_shows(self) -> None:
        """C181 — one `sudo cat` per machine holding a file the review shows, never per file
        in the directory: a file both machines already agree on is not read.
        """
        context, source, target = self._four_files()

        await AptSyncJob(context).plan()

        assert [call for call in all_calls(source) if "apt.conf.d" in call and call.startswith("sudo cat")] == [
            "sudo cat /etc/apt/apt.conf.d/10add",
            "sudo cat /etc/apt/apt.conf.d/20update",
        ]
        assert [call for call in all_calls(target) if "apt.conf.d" in call and call.startswith("sudo cat")] == [
            "sudo cat /etc/apt/apt.conf.d/30delete",
            "sudo cat /etc/apt/apt.conf.d/20update",
        ]


class TestRepositoryConflicts:
    """Ruling 6: a repository file present on both machines with different content is
    overwritten silently — EXCEPT when it feeds a package the target recorded
    machine-specific, which is the one `/etc/apt` change the user is still asked about.
    """

    @pytest.mark.asyncio
    async def test_a_changed_repository_with_no_machine_specific_package_is_overwritten_silently(self) -> None:
        """C27 — the ordinary case, and the reason the trigger is narrow: two machines whose
        repository definitions have drifted are meant to converge, not to negotiate.
        """
        context, _source, _target = differing_repo_context(recorded="machine_specific: {}\n")

        plan = await AptSyncJob(context).plan()

        assert not any(group.action == REPO_CONFLICT_REVIEW_ACTION for group in plan.groups)

    @pytest.mark.asyncio
    async def test_a_changed_repository_feeding_a_machine_specific_package_asks_and_shows_both_versions(self) -> None:
        """C28, C29, H56 — the entry carries both whole files, the target's first — the user asked for the
        two versions, not a unified diff — and offers exactly the two answers.
        """
        context, _source, _target = differing_repo_context(recorded=decision_file("apt:package:curl"))

        rounds = await review_rounds(
            AptSyncJob(context), {"apt:package:vendor-tool": Decision.APPLY}, ignore_item_failures=True
        )

        group = next(g for g in rounds[1] if g.action == REPO_CONFLICT_REVIEW_ACTION)
        entry = group.entries[0]
        assert entry.label == "vendor.list"
        assert entry.versions == (_VENDOR_LIST, _CHANGED_VENDOR)
        assert entry.detail is not None and "curl" in entry.detail

    @pytest.mark.asyncio
    async def test_overwriting_a_conflict_writes_the_sources_version(self) -> None:
        """C34, H26 — answering "overwrite" writes the source's version of the file."""
        context, _source, target = differing_repo_context(recorded=decision_file("apt:package:curl"))
        job = AptSyncJob(context)

        # The install that carries the file is what raises the question, and this fixture's
        # target offers no origin for it after the refresh — so the item fails `PKG-FR-APT-ORIGIN-VERIFY` once the
        # file has landed, which is the write under test.
        await review_rounds(
            job,
            {"apt:package:vendor-tool": Decision.APPLY, "apt:conflict:vendor.list": Decision.APPLY},
            ignore_item_failures=True,
        )

        assert any(
            "sudo install" in c and c.endswith("/etc/apt/sources.list.d/vendor.list") for c in all_calls(target)
        )

    @pytest.mark.asyncio
    async def test_skipping_a_conflict_writes_nothing_and_fails_the_package_that_needed_it(self) -> None:
        """C35, H27 — the coupling §4.3 requires: a skipped conflict is not the same as no conflict.
        The package the user ticked depends on that file for its origin, so installing it
        anyway would deliver the wrong vendor's software — exactly what `PKG-FR-APT-IDENTITY` exists to stop.
        """
        context, _source, target = _repo_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-a\n", ""),
                "dpkg-query": CommandResult(0, "pkg-a\t1.0\n", ""),
                "apt-cache policy": CommandResult(0, _policy_block("pkg-a", "https://vendor.example.com/apt"), ""),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _CHANGED_VENDOR), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-new", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _CHANGED_VENDOR, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "curl\n", ""),
                "dpkg-query": CommandResult(0, "curl\t8.0\n", ""),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _VENDOR_LIST), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-old", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                "apt.decisions.yaml": CommandResult(0, decision_file("apt:package:curl"), ""),
                "apt-cache policy": CommandResult(0, _policy_block("curl", "https://vendor.example.com/apt"), ""),
            },
        )
        job = AptSyncJob(context)
        install_reviewer(job, {"apt:package:pkg-a": Decision.APPLY})

        with pytest.raises(PackageItemFailures) as exc_info:
            await job.execute()

        failures = {diff.item_id: message for diff, message in exc_info.value.failures}
        assert set(failures) == {"apt:package:pkg-a"}
        assert "/etc/apt/sources.list.d/vendor.list" in failures["apt:package:pkg-a"]
        assert not any(
            "sudo install" in c and c.endswith("/etc/apt/sources.list.d/vendor.list") for c in all_calls(target)
        )
        assert not real_installs(target)

    @pytest.mark.asyncio
    async def test_skipping_a_conflict_fails_every_package_whose_origin_needed_it(self) -> None:
        """C171 — "every approved package" is a set, not one package: both installs took
        their origin from `vendor.list`, so declining the overwrite fails both, each naming
        the file, and neither is installed from the target's own version of the repository.
        """
        context, _source, target = _repo_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-a\npkg-b\n", ""),
                "dpkg-query": CommandResult(0, "pkg-a\t1.0\npkg-b\t1.0\n", ""),
                "apt-cache policy": CommandResult(
                    0,
                    _policy_block("pkg-a", "https://vendor.example.com/apt")
                    + _policy_block("pkg-b", "https://vendor.example.com/apt"),
                    "",
                ),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _CHANGED_VENDOR), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-new", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _CHANGED_VENDOR, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "curl\n", ""),
                "dpkg-query": CommandResult(0, "curl\t8.0\n", ""),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _VENDOR_LIST), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-old", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                "apt.decisions.yaml": CommandResult(0, decision_file("apt:package:curl"), ""),
                "apt-cache policy": CommandResult(0, _policy_block("curl", "https://vendor.example.com/apt"), ""),
            },
        )
        job = AptSyncJob(context)
        install_reviewer(job, {"apt:package:pkg-a": Decision.APPLY, "apt:package:pkg-b": Decision.APPLY})

        with pytest.raises(PackageItemFailures) as exc_info:
            await job.execute()

        failures = {diff.item_id: message for diff, message in exc_info.value.failures}
        assert set(failures) == {"apt:package:pkg-a", "apt:package:pkg-b"}
        for message in failures.values():
            assert "/etc/apt/sources.list.d/vendor.list" in message
        assert not real_installs(target)

    @pytest.mark.asyncio
    async def test_a_conflict_whose_only_install_was_declined_is_never_asked_about(self) -> None:
        """C177 — the article's own gate, read exactly: the question is raised only for a
        repository this run writes because an APPROVED package comes from it. `vendor-tool`
        is declined, so nothing writes `vendor.list` and there is nothing to decide — which
        is why the question waits for the first round's answers rather than being built from
        the installs merely proposed.
        """
        context, _source, target = differing_repo_context(recorded=decision_file("apt:package:curl"))
        job = AptSyncJob(context)

        rounds = await review_rounds(job, {})

        assert not any(group.action == REPO_CONFLICT_REVIEW_ACTION for rnd in rounds for group in rnd)
        assert not any(
            "sudo install" in cmd and cmd.endswith("/etc/apt/sources.list.d/vendor.list") for cmd in all_calls(target)
        )

    @pytest.mark.asyncio
    async def test_a_differing_repository_no_install_would_write_raises_no_question(self) -> None:
        """C36 — the gate `PKG-FR-REPO-CONFLICT` puts in front of the question: `vendor-tool` is on both
        machines, so no install proposes to write `vendor.list`, and a file this run would
        not write is not a decision the user could act on. Nothing is asked, nothing is
        written, and neither copy is even read.
        """
        context, source, target = _repo_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
                "apt-cache policy": CommandResult(
                    0, _policy_block("vendor-tool", "https://vendor.example.com/apt"), ""
                ),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _CHANGED_VENDOR), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-new", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _CHANGED_VENDOR, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "vendor-tool\ncurl\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\ncurl\t8.0\n", ""),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _VENDOR_LIST), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-old", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                "apt.decisions.yaml": CommandResult(0, decision_file("apt:package:curl"), ""),
                "apt-cache policy": CommandResult(
                    0, _policy_block("vendor-tool", "https://vendor.example.com/apt"), ""
                ),
            },
        )
        job = AptSyncJob(context)
        install_reviewer(job, {})

        await job.execute()

        assert job._accepted_plan is not None  # pyright: ignore[reportPrivateUsage]
        assert not any(  # pyright: ignore[reportPrivateUsage]
            group.action == REPO_CONFLICT_REVIEW_ACTION
            for group in job._accepted_plan.groups  # pyright: ignore[reportPrivateUsage]
        )
        assert not any(
            "sudo install" in cmd and cmd.endswith("/etc/apt/sources.list.d/vendor.list") for cmd in all_calls(target)
        )
        for machine in (source, target):
            assert not any("cat /etc/apt/sources.list.d/vendor.list" in cmd for cmd in all_calls(machine))

    @pytest.mark.asyncio
    async def test_the_conflict_computation_costs_one_batched_policy_call(self) -> None:
        """C39 — both `/etc/apt` follow-ups share one computation (§4.4): a run whose repository
        deletion has to be judged AND whose conflict has to be triggered asks the target's
        apt about its own packages once, not twice.
        """
        context, _source, target = _repo_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "vendor-tool\n", ""),
                "dpkg-query": CommandResult(0, "vendor-tool\t1.0\n", ""),
                "apt-cache policy": CommandResult(
                    0, _policy_block("vendor-tool", "https://vendor.example.com/apt"), ""
                ),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("vendor.list", _CHANGED_VENDOR), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d-new", "vendor.list"), ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "vendor.gpg"), ""),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _CHANGED_VENDOR, ""),
            },
            target_responses={
                "apt-mark showmanual": CommandResult(0, "curl\n", ""),
                "dpkg-query": CommandResult(0, "curl\t8.0\n", ""),
                _SOURCE_SCAN_CMD: CommandResult(
                    0, _scan_line("vendor.list", _VENDOR_LIST) + _scan_line("gone.list", _RIVAL_LIST), ""
                ),
                "find /etc/apt/sources.list.d": CommandResult(
                    0, sha256_line("d-old", "vendor.list") + sha256_line("d9", "gone.list"), ""
                ),
                "cat /etc/apt/sources.list.d/vendor.list": CommandResult(0, _VENDOR_LIST, ""),
                "cat /etc/apt/sources.list.d/gone.list": CommandResult(0, _RIVAL_LIST, ""),
                "apt.decisions.yaml": CommandResult(0, decision_file("apt:package:curl"), ""),
                "apt-cache policy": CommandResult(0, _policy_block("curl", "https://vendor.example.com/apt"), ""),
            },
        )

        job = AptSyncJob(context)
        rounds = await review_rounds(job, {"apt:package:vendor-tool": Decision.APPLY}, ignore_item_failures=True)

        assert any(g.action == REPO_CONFLICT_REVIEW_ACTION for g in rounds[1])
        # Exactly two policy calls reach the target at plan time: the manifest/origin one
        # (`capture_target_items`), and ONE shared by both `/etc/apt` follow-ups — never one
        # follow-up call each.
        assert len([c for c in all_calls(target) if "apt-cache policy" in c]) == 2


class TestOneReviewPerRun:
    """Every apt prompt precedes the job's first mutating command, unconditionally."""

    @pytest.mark.asyncio
    async def test_a_package_the_target_had_no_candidate_for_is_installed_in_one_review(self) -> None:
        """A51 — At plan time the target's apt reports no candidate at all; the repository this
        run installs supplies one. The package is classified from the SOURCE's origin and
        the file declaring it, so its actionability never depended on a repository this run
        had not written yet — and one screen is enough.
        """
        policy_results = [CommandResult(0, _POLICY_NO_CANDIDATE, ""), CommandResult(0, _POLICY_AVAILABLE, "")]
        state = {"calls": 0}

        def _target(cmd: str, **_: object) -> CommandResult:
            if "apt-cache policy" in cmd:
                index = min(state["calls"], len(policy_results) - 1)
                state["calls"] += 1
                return policy_results[index]
            for pattern, result in {
                "echo $HOME": CommandResult(0, "/home/target-user", ""),
                "apt-mark showmanual": CommandResult(0, "", ""),
                "test -f": CommandResult(1, "", ""),
                "apt-get --dry-run install": CommandResult(0, "Inst pkg-a (1.0)\n", ""),
            }.items():
                if pattern in cmd:
                    return result
            return CommandResult(0, "", "")

        context, _source, target = _repo_context(
            source_responses={
                "apt-mark showmanual": CommandResult(0, "pkg-a\n", ""),
                "dpkg-query": CommandResult(0, "pkg-a\t1.0\n", ""),
                "apt-cache policy": CommandResult(0, _policy_block("pkg-a", "https://example.com"), ""),
                _SOURCE_SCAN_CMD: CommandResult(0, _scan_line("foo.sources", _DEB822_FOO), ""),
                "find /etc/apt/sources.list.d": CommandResult(0, sha256_line("d1", "foo.sources"), ""),
                "cat /etc/apt/sources.list.d/foo.sources": CommandResult(0, _DEB822_FOO, ""),
                "find /etc/apt/keyrings": CommandResult(0, sha256_line("k1", "foo.gpg"), ""),
            },
            target_side_effect=_target,
        )
        job = AptSyncJob(context)
        reviewer = CountingReviewer({"apt:source:foo.sources": Decision.APPLY, "apt:package:pkg-a": Decision.APPLY})
        job.context = dataclasses.replace(job.context, reviewer=reviewer)

        await job.execute()

        assert len(reviewer.calls) == 1
        assert "apt:package:pkg-a" in actionable_entry_ids(reviewer.calls[0])
        assert any(c.startswith("sudo DEBIAN") and "install" in c and "pkg-a" in c for c in all_calls(target))

    @pytest.mark.asyncio
    async def test_a_run_that_rewrites_etc_apt_still_reviews_exactly_once(self) -> None:
        """H13, H36 — The general property, asserted against the run shape that used to trigger the
        second screen: the pin the user is deleting really is deleted, `/etc/apt` really is
        refreshed, and the user is still asked exactly once.
        """
        job, target, reviewer = _pinned_target_only_package_context(**{"apt:pin:curl-pin": Decision.APPLY})

        await job.execute()

        commands = all_calls(target)
        assert any(c.startswith("sudo rm --force") and "curl-pin" in c for c in commands)
        assert any(c.startswith("sudo apt-get update") for c in commands)
        assert len(reviewer.calls) == 1


class TestMarkReconciliationReadsTheRightSet:
    """Which apt items a machine still HAS, for the marks whose item may have left it. Both
    halves matter: a check that is too narrow drops a mark on software the user still has,
    and one that is too wide never drops anything.
    """

    @staticmethod
    def _context(*, decisions: str, target_extra: dict[str, CommandResult]) -> JobContext:
        context, _source, _target = make_context(
            source_responses=_NO_PACKAGES,
            target_responses={
                "apt-mark showmanual": CommandResult(0, "", ""),
                "apt.decisions.yaml": CommandResult(0, decisions, ""),
                **target_extra,
            },
        )
        return context

    @pytest.mark.asyncio
    async def test_a_marked_package_apt_calls_automatic_keeps_its_mark(self) -> None:
        """H199 — the check is dpkg's installed set, not this job's `apt-mark showmanual`
        manifest: a marked package apt has reclassified as automatically installed is still
        on the machine, and the mark still keeps it."""
        context = self._context(
            decisions=decision_file("apt:package:vendor-tool"),
            target_extra={_STATUS_QUERY: installed_on_target("vendor-tool", "keeper")},
        )
        job = AptSyncJob(context)
        install_reviewer(job, {})

        await job.execute()

        assert not [cmd for cmd in all_calls(context.target) if "mv --force" in cmd]  # pyright: ignore[reportArgumentType]

    @pytest.mark.asyncio
    async def test_a_marked_package_dpkg_no_longer_reports_is_dropped(self) -> None:
        """H200 — the package went, by whatever route; the entry keeping it goes too."""
        context = self._context(
            decisions=decision_file("apt:package:vendor-tool"),
            target_extra={_STATUS_QUERY: installed_on_target("keeper")},
        )
        job = AptSyncJob(context)
        install_reviewer(job, {})

        await job.execute()

        rewrites = [cmd for cmd in all_calls(context.target) if "mv --force" in cmd]  # pyright: ignore[reportArgumentType]
        assert len(rewrites) == 1
        assert "vendor-tool" not in rewrites[0]

    @pytest.mark.asyncio
    async def test_a_marked_apt_config_file_that_is_gone_is_dropped(self) -> None:
        """H201 — `/etc/apt/apt.conf.d` is the one non-package class a mark can name, and the
        directory listing is what says whether the file is still there."""
        context = self._context(
            decisions=(
                'machine_specific:\n  "apt:config:99conf":\n    item_class: apt_config\n'
                "    label: \"99conf\"\n    reason: null\n    recorded_at: '2026-07-26T00:00:00Z'\n"
            ),
            target_extra={
                _STATUS_QUERY: installed_on_target("keeper"),
                "find /etc/apt/apt.conf.d": CommandResult(0, "", ""),
            },
        )
        job = AptSyncJob(context)
        install_reviewer(job, {})

        await job.execute()

        rewrites = [cmd for cmd in all_calls(context.target) if "mv --force" in cmd]  # pyright: ignore[reportArgumentType]
        assert len(rewrites) == 1
        assert "99conf" not in rewrites[0]

    @pytest.mark.asyncio
    async def test_a_marked_apt_config_file_still_there_keeps_its_mark(self) -> None:
        """H202 — the same listing, the other answer."""
        context = self._context(
            decisions=(
                'machine_specific:\n  "apt:config:99conf":\n    item_class: apt_config\n'
                "    label: \"99conf\"\n    reason: null\n    recorded_at: '2026-07-26T00:00:00Z'\n"
            ),
            target_extra={
                _STATUS_QUERY: installed_on_target("keeper"),
                "find /etc/apt/apt.conf.d": CommandResult(0, sha256_line("c1", "99conf"), ""),
            },
        )
        job = AptSyncJob(context)
        install_reviewer(job, {})

        await job.execute()

        assert not [cmd for cmd in all_calls(context.target) if "mv --force" in cmd]  # pyright: ignore[reportArgumentType]

    @pytest.mark.asyncio
    async def test_an_entry_naming_a_hold_is_never_dropped(self) -> None:
        """H203 — a hold can never be recorded at all, so an entry naming one is a hand edit;
        this pass has no opinion about it and leaves it alone."""
        context = self._context(
            decisions=(
                'machine_specific:\n  "apt:hold:pkg-a":\n    item_class: apt_package\n'
                "    label: \"pkg-a\"\n    reason: null\n    recorded_at: '2026-07-26T00:00:00Z'\n"
            ),
            target_extra={_STATUS_QUERY: installed_on_target("keeper")},
        )
        job = AptSyncJob(context)
        install_reviewer(job, {})

        await job.execute()

        assert not [cmd for cmd in all_calls(context.target) if "mv --force" in cmd]  # pyright: ignore[reportArgumentType]

    @pytest.mark.asyncio
    async def test_a_machine_with_no_marks_pays_no_presence_read(self) -> None:
        """H204 — the ordinary run costs nothing: with no decision file there is nothing to
        reconcile, so no installed-set read is issued on its account."""
        quiet = self._context(decisions="machine_specific: {}\n", target_extra={})
        marked = self._context(
            decisions=decision_file("apt:package:vendor-tool"),
            target_extra={_STATUS_QUERY: installed_on_target("vendor-tool", "keeper")},
        )
        for context in (quiet, marked):
            job = AptSyncJob(context)
            install_reviewer(job, {})
            await job.execute()

        status_reads = [
            len([cmd for cmd in all_calls(context.target) if _STATUS_QUERY in cmd])  # pyright: ignore[reportArgumentType]
            for context in (quiet, marked)
        ]
        assert status_reads[0] == 0
        assert status_reads[1] > 0
