"""Integration tests proving the tracer's end-to-end apt_sync path against real VMs.

`apt_sync` (plan 02-03) claims that a package missing on the target travels source
capture -> target query -> diff -> apt_sync's own batched review (each manager reviews
its own diffs inside its own `execute()`, per the corrected `PKG-FR-BATCHED`; there is no
cross-manager coordinator) -> `apt-get install` on the target. Plan 02-03's own unit
tests only prove that shape against a mocked executor; this module is the VM-level proof
against real apt/dpkg/sudo.

The tests drive each manager's review non-interactively through
`PCSWITCHER_PACKAGE_REVIEW_AUTOMATION` (`PKG-FR-NO-TERMINAL`'s hidden test hook,
`jobs.packages.review`) rather than through a real TTY, and assert against the target's
own package-manager or filesystem state (`apt-mark showmanual`, `/etc/apt`, `snap list`,
the pushed snippet registry) -- never against pc-switcher's log text -- except where an
explicit witness legitimately needs the run's own output: the flatpak ORIGIN_MISMATCH
finding, because a REPORT_ONLY diff changes nothing anywhere, and the non-interactive
skip-all claims, whose subject includes what a run with nobody to ask must SAY. Those read
the output through
`collapse_run_output`, which is where the wrapping every Rich renderer applies is dealt
with once, and each matches a whole phrase the code owns rather than a bare name: the log
records every command's own output verbatim at DEBUG (`PKG-FR-LOG-VERBATIM`) and every
config here sets `tui: DEBUG`, so a filename appearing SOMEWHERE in a run is no evidence
of anything. `apt-cache rdepends` output is also read to pick a safe removal candidate
before either machine's package state is touched.

The classes below are SCENARIOS, not one claim each. A `pc-switcher sync` costs 30-40s of
wall clock whatever it converges, so the number of runs is the whole cost of this module
(#216) -- and claims that want the same shape of run share one. Each class states which
premise its claims share, and each test's docstring lists every contract id it settles, so
what is proven stays traceable to
docs/dev/package-sync-scenario-coverage.md. Three shapes recur:

- a run with nobody to ask, which applies nothing and is the only run that PRINTS every
  review group (`TestARunWithNobodyToAsk`);
- runs whose subject is a removal, which only a real `apt-get remove` or `snap remove` on a
  real machine can witness (`TestWhatARealRemovalTakesWithIt`,
  `TestSkipAlwaysIsInertInBothRoles`);
- runs that FAIL, ABORT or are KILLED, which no converging run can carry and which
  therefore keep a sync each.

The plainly converging run -- one seeded divergence per manager, rehearsed, converged and
re-run to a fixed point -- is not here: it rides on the syncs `test_end_to_end_sync.py` and
`test_dry_run.py` already make.

Every helper these tests seed, converge and assert with lives in
`package_sync_scenario.py`. Its pure parsing helpers (`nonblank_lines`,
`parse_dpkg_installed`) have no I/O of their own and are unit-tested directly in
`tests/unit/jobs/test_package_sync_candidate_selection.py`, independent of VM access.

Subjects: every test here needs a package it may hold, diverge, remove and reinstall, and
a stock Ubuntu 24.04 VM offers none for snap (only `SNAP_REMOVAL_DENYLIST` members), none
at all for flatpak (which is not installed), and no apt package that is not one the machine
or pc-switcher itself needs. Those subjects are therefore CREATED --
`tests/integration/scripts/internal/vm-test-fixtures.sh`, baked into the baseline snapshot
by provisioning and re-applied by the module-scoped `vm_test_fixtures` fixture. No test in
this module declines to run for want of a subject: a missing subject is a broken machine
and fails naming what is missing and which script creates it. Which apt package plays which
role is pinned in `FIXTURE_APT_SUBJECTS` and handed out once per module by `apt_subjects`,
which only verifies both machines carry them.

Preconditions, not teardown: a test states the package state it needs and converges to it
(`ensure_absent`, `ensure_installed_and_manual` for apt, `ensure_snaps_installed` behind
`snap_subjects`/`holdable_snaps` for snap) instead of putting the machines back afterwards.
What one scenario leaves behind is usually what the next one wanted anyway, so the converger
reads and returns. Nobody restores the packages at the end either:
`run-integration-tests.sh` replaces both VMs' subvolumes with their baseline btrfs
snapshots and reboots before every run, which is what makes the machines identical run to
run -- so a package left removed costs nothing and undoing it would.

Cleanup that costs nothing -- `/etc/apt` files, markers, holds, `refresh.hold`, paths taken
aside -- stays in each test's `finally`, and the `/etc/apt` half has to: a synthetic
repository left configured makes every later `apt-get update` on that machine slower and
noisier for the rest of the run. What a test INSTALLED is left installed. Every package built
or fetched here is uuid-suffixed or comes from a repository the same test declared, so no
later selection or assertion reaches it and the review lines it may raise are left unapproved
by the automation hook's SKIP_ONCE default -- an `apt-get purge` would spend seconds of dpkg
work undoing what the next run's baseline reset undoes anyway.

The flatpak subject is the REAL Flathub, and its app is provisioned on pc1 only, so the
source->target divergence a converging run needs is part of the baseline rather than
something a test manufactures. A locally built stand-in repository would only ever test
this project's model of a remote; #215's key replication is about a real remote's real
trust configuration (`FIXTURE_FLATPAK_APP`).
"""

from __future__ import annotations

import asyncio
import re
import shlex
from uuid import uuid4

import pytest

from pcswitcher.executor import BashLoginRemoteExecutor
from pcswitcher.jobs.apt_sync.commands import install_args, simulate_apt_transaction
from pcswitcher.jobs.apt_sync.items import AptPackageItem
from pcswitcher.jobs.flatpak_sync import FlatpakItem
from pcswitcher.jobs.packages.review import Decision
from pcswitcher.jobs.packages.state import (
    DecisionFile,
    SnippetRegistry,
)
from pcswitcher.jobs.packages.unreproducible import UnreproducibleItem
from pcswitcher.models import CommandResult
from tests.integration import SKIP_INSTALL_ON_TARGET
from tests.integration.jobs.package_sync_scenario import (
    APT_KEYRINGS_DIR,
    APT_PREFERENCES_DIR,
    APT_SOURCES_DIR,
    APT_TIMER_DURATION_SLACK,
    APT_TIMER_EXPECTED_DURATION,
    APT_TIMER_RESTORE_UNIT,
    APT_TIMERS,
    CONTINUE_TEST_MARKER_FAIL,
    CONTINUE_TEST_MARKER_INSTALL_FIRST,
    CONTINUE_TEST_MARKER_INSTALL_SECOND,
    CONTINUE_TEST_MARKERS,
    DELIBERATE_FAILURE_MESSAGE,
    ESM_SOURCE_BODIES,
    FIXTURE_UNUSED_FLATPAK_REMOTE,
    HOLD_POLL_INTERVAL_SECONDS,
    HOLD_POLL_TIMEOUT_SECONDS,
    KILL_RUNNING_SYNC_CMD,
    REGISTRY_DIR_RELPATH,
    REMOVAL_SUBJECT_DEB,
    REMOVAL_SUBJECT_PATH,
    REMOVAL_SUBJECT_SNAP,
    REMOVAL_SUBJECT_SNAP_DIR,
    SNAP_HOLD_DURATION_SLACK,
    SNAP_HOLD_EXPECTED_DURATION,
    SNAP_STORE_OFFLINE_CMD,
    SNAP_STORE_ONLINE_CMD,
    STOCK_DIRECTORIES,
    SYNTHETIC_PACKAGE_VERSION,
    SYNTHETIC_REPO_HOST,
    UNASKED_ITEM_MARKER,
    VENDOR_PACKAGE,
    VENDOR_REPO_URI,
    VERSION_SUBJECT_PATH,
    AptSubjects,
    AptTimerBaseline,
    a_name_apt_knows_the_machine_does_not_have,
    alternate_snap_revision,
    apt_config_item_id,
    apt_get_update,
    apt_timer_states,
    apt_update_lines_naming,
    arm_apt_timers,
    author_snippet,
    automation_env_assignment,
    automation_env_assignment_multi,
    cancel_pending_apt_timer_restore,
    capture_machine_package_state,
    capture_system_refresh_hold,
    cleanup_in_parallel,
    clear_version_witness,
    collapse_run_output,
    collateral_removal_item_id,
    create_conflicting_apt_conf_file,
    create_extra_on_target_apt_package,
    create_sideloaded_snap,
    create_synthetic_pin,
    create_synthetic_repo_and_key,
    create_unowned_marker,
    create_versioned_unowned_marker,
    decision_file_exists,
    dependency_subjects,
    dpkg_has,
    engage_system_refresh_hold,
    ensure_absent,
    ensure_installed_and_manual,
    finish_both,
    flatpak_app_rows,
    flatpak_install_snippet_body,
    flatpak_no_remote_item_id,
    flatpak_remote_row,
    flatpak_subject,
    folder_sync_section,
    hand_deb_install_snippet_body,
    holdable_snaps,
    home_dir,
    install_a_hand_downloaded_deb,
    install_from_a_repo_the_target_lacks,
    install_from_the_vendor_repository,
    install_local_deb,
    install_snippet_body,
    installed_base_snap,
    job_display_name,
    job_outcome_statuses,
    machine_utc_now,
    marker_version,
    no_candidate_item_id,
    nonblank_lines,
    parse_dpkg_installed,
    parse_rfc3339_utc,
    parse_snap_list_names_revisions,
    path_exists,
    pending_apt_timer_restore,
    publish_a_cascading_pair,
    publish_a_pinned_lower_version,
    publish_a_rival_candidate,
    publish_versioned_dependencies,
    purge_local_deb,
    put_paths_back,
    read_apt_conf_file,
    remove_apt_conf_file,
    remove_sideloaded_snap,
    remove_the_rival_candidate,
    remove_unowned_marker,
    restore_apt_timer_mask,
    restore_auto_marked_package,
    restore_flatpak_source_baseline,
    restore_flatpak_target_baseline,
    restore_system_refresh_hold,
    sideload_snippet_body,
    snap_notes,
    snap_revision,
    snap_saved_rows,
    snap_sideload_item_id,
    snap_subjects,
    strand_the_source_flatpak_remote,
    take_paths_aside,
    undeclare_local_repository,
    undeclare_the_vendor_repository,
    unowned_item_id,
    version_snippet_body,
    versions_and_manual_marks,
    witness_ran_on,
    write_apt_sync_config,
    write_package_sync_config,
)

pytestmark = pytest.mark.area_package


@pytest.fixture(scope="module", autouse=True)
def _package_sync_subjects(package_sync_subjects: None) -> None:  # pyright: ignore[reportUnusedFunction]
    """Every test here operates on a real snap or flatpak, so both VMs must own one before
    any of them runs (`conftest.package_sync_subjects`).
    """
    _ = package_sync_subjects


class TestTheAptOriginModelOnRealRepositories:
    """`PKG-FR-APT-ORIGIN-DERIVED` and `PKG-FR-APT-ORIGIN-VERIFY` against a repository apt
    really fetches from.

    Everything the unit tier proves here it proves against `apt-cache policy` output written
    by hand, which is the one thing the model is about: which version apt would install, from
    which of several repositories, once priorities and version ordering are applied. A run
    that carries a repository and its key to the target and then installs from it is the only
    place that arithmetic is done by apt rather than by the test.

    Both halves share one declaration of the vendor repository on the source, which is a
    network fetch and an `apt-get update` (#216): the second half purges what the first
    installed on the target and publishes the rival there, so the two runs differ in the
    target's own arithmetic and in nothing else.
    """

    async def test_the_vendor_repository_travels_and_then_loses_to_a_rival_on_the_target(  # noqa: PLR0913, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """A29, A41, A42.

        Run 1: pc1 has a package from a vendor repository pc2 does not have; approving the
        install carries that repository and its signing key across, and pc2's own apt then
        installs the vendor's build. The whole chain is asserted on pc2's own state -- the
        `.sources` file and the keyring the approval derived, the package in `apt-mark
        showmanual`, and `apt-cache policy` naming the vendor as where it came from.

        Between the runs pc2 loses that package again and gains a rival: another repository
        offering the same name at a higher version, and a pin holding the vendor's build at
        priority 1.

        Run 2: the vendor's repository is on pc2 and still does not win, so after the run's
        `apt-get update` pc2's candidate is somebody else's software. That install is refused
        as its own failure naming both origins, and nothing of that name is installed. A
        second, ordinary install approved in the same run lands anyway, which is what makes
        the refusal one item's failure rather than the run's.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        other_candidate = apt_subjects.install_direction[0]
        vendor_item_id = AptPackageItem(name=VENDOR_PACKAGE, version="").item_id
        source_filename = key_filename = ""
        repo_dir = list_filename = pin_filename = ""
        try:
            source_filename, key_filename = await install_from_the_vendor_repository(pc1_executor)
            source_dest = f"{APT_SOURCES_DIR}/{source_filename}"
            key_dest = f"{APT_KEYRINGS_DIR}/{key_filename}"

            absent = await pc2_executor.run_command(
                f"test ! -e {shlex.quote(source_dest)} && test ! -e {shlex.quote(key_dest)}",
                login_shell=False,
                timeout=10.0,
            )
            assert absent.success, "the vendor repository is already on pc2, so nothing here would be derived"

            await write_apt_sync_config(pc1_executor)

            # -- run 1: the repository travels and the vendor's build lands --------------
            first = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment(vendor_item_id)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=600.0,
                login_shell=True,
            )
            assert first.success, (
                f"pc-switcher sync exited {first.exit_code}.\nstdout: {first.stdout}\nstderr: {first.stderr}"
            )

            landed = await pc2_executor.run_command(
                f"sudo test -f {shlex.quote(source_dest)} && sudo test -f {shlex.quote(key_dest)}",
                login_shell=False,
                timeout=10.0,
            )
            assert landed.success, (
                f"the approved install did not carry {source_dest} and {key_dest} to pc2.\n"
                f"stdout: {first.stdout}\nstderr: {first.stderr}"
            )
            manual = await pc2_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0)
            assert VENDOR_PACKAGE in nonblank_lines(manual.stdout), (
                f"{VENDOR_PACKAGE} was not installed on pc2.\nstdout: {first.stdout}\nstderr: {first.stderr}"
            )
            policy = await pc2_executor.run_command(
                f"apt-cache policy {shlex.quote(VENDOR_PACKAGE)}", login_shell=False, timeout=30.0
            )
            assert VENDOR_REPO_URI.removeprefix("https://") in policy.stdout, (
                f"pc2 has {VENDOR_PACKAGE} but apt names no {VENDOR_REPO_URI} version for it, so the copy that "
                f"landed is not the vendor's.\n{policy.stdout}"
            )

            # -- between the runs: pc2 loses the package and gains a rival for its name ---
            purged = await pc2_executor.run_command(
                f"sudo DEBIAN_FRONTEND=noninteractive apt-get purge --assume-yes {shlex.quote(VENDOR_PACKAGE)}",
                login_shell=False,
                timeout=180.0,
            )
            assert purged.success, f"Failed to purge {VENDOR_PACKAGE} from pc2 between the runs: {purged.stderr}"
            repo_dir, list_filename, pin_filename = await publish_a_rival_candidate(pc2_executor)

            # One apt transaction on each machine, run at once: they contend on nothing.
            _ = await asyncio.gather(
                ensure_installed_and_manual(pc1_executor, other_candidate),
                ensure_absent(pc2_executor, other_candidate),
            )

            # -- run 2: the target's own arithmetic refuses the vendor's build -----------
            decisions = {
                vendor_item_id: Decision.APPLY,
                AptPackageItem(name=other_candidate, version="").item_id: Decision.APPLY,
            }
            second = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)} "
                "pc-switcher sync pc2 --yes --allow-first-sync --allow-out-of-order",
                timeout=600.0,
                login_shell=True,
            )
            assert not second.success, (
                "a refused install is its own failure, so the run must not report success.\n"
                f"stdout: {second.stdout}\nstderr: {second.stderr}"
            )

            installed = parse_dpkg_installed(
                (
                    await pc2_executor.run_command(
                        "dpkg-query --show --showformat='${Package}\\t${Status}\\n'", login_shell=False, timeout=20.0
                    )
                ).stdout
            )
            assert VENDOR_PACKAGE not in installed, (
                f"pc2 installed {VENDOR_PACKAGE} from {repo_dir} -- the verification let through a build that is "
                f"not the one pc1 has"
            )
            assert other_candidate in installed, (
                f"{other_candidate} was not installed, so the refusal ended the run instead of failing one item.\n"
                f"stdout: {second.stdout}\nstderr: {second.stderr}"
            )

            collapsed = collapse_run_output(second.stdout + second.stderr)
            assert f"{VENDOR_PACKAGE} was not installed:" in collapsed, (
                f"the run did not report {VENDOR_PACKAGE} as refused.\n"
                f"stdout: {second.stdout}\nstderr: {second.stderr}"
            )
            assert (
                f"has it from {VENDOR_REPO_URI.removeprefix('https://')}, but after this run's apt-get update"
                in collapsed
            ), f"the refusal did not name the origin pc1 has it from.\n{collapsed}"
            assert f"would install it from {repo_dir}" in collapsed, (
                f"the refusal did not name the origin pc2 would have taken it from.\n{collapsed}"
            )
        finally:

            async def clean_the_source() -> None:
                if source_filename:
                    await undeclare_the_vendor_repository(pc1_executor, source_filename, key_filename)

            async def clean_the_target() -> None:
                if repo_dir:
                    await remove_the_rival_candidate(pc2_executor, repo_dir, list_filename, pin_filename)
                if source_filename:
                    await undeclare_the_vendor_repository(pc2_executor, source_filename, key_filename)

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestTheRehearsalSeesADowngrade:
    """`install_args` against apt's own refusal of downgrades under `--assume-yes`.

    The unit tier feeds `Collateral.classify` `Inst <name> [<old>] (<new>)` lines written by
    hand. Only real apt shows whether such a line is ever printed: without
    `--allow-downgrades`, apt aborts a transaction containing a downgrade before printing any.
    """

    async def test_a_downgrade_is_rehearsed_and_parsed_not_refused(
        self, pc2_executor: BashLoginRemoteExecutor
    ) -> None:
        """D73 — a target whose pinned candidate is below the installed version: the rehearsal of the
        exact arguments the real install uses succeeds and names both versions."""
        name = f"pcswitcher-it-dg-{uuid4().hex[:12]}"
        repo_dir = list_filename = pin_filename = ""
        try:
            await install_local_deb(pc2_executor, name, version="2.0")
            repo_dir, list_filename, pin_filename = await publish_a_pinned_lower_version(pc2_executor, name)

            preview = await simulate_apt_transaction(pc2_executor, install_args([name]))

            assert preview.install_versions.get(name) == ("2.0", "1.0"), preview.raw
        finally:
            if repo_dir:
                await remove_the_rival_candidate(pc2_executor, repo_dir, list_filename, pin_filename)
            await purge_local_deb(pc2_executor, name)


class TestAnApprovedDependencyBecomesManual:
    """`PKG-FR-APT-MANUAL-MARK` against the case apt itself gets wrong: installing by name a
    package marked automatic, which another installed package depends on, changes its version
    and leaves it automatic. Only real apt shows that, or that marking it is enough.
    """

    async def test_an_approved_automatic_package_is_manual_after_an_upgrade_or_a_downgrade(
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """A83 — pc2 has two packages as another package's dependencies, one below and one
        above pc1's version. One run with both approved leaves both at pc1's version and in
        pc2's `apt-mark showmanual`. The dependency the upgrade takes along moves too and
        stays automatic.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        subjects = dependency_subjects()
        up, down, aux, dependent = subjects.upgraded, subjects.downgraded, subjects.collateral, subjects.dependent
        try:
            _ = await finish_both(
                publish_versioned_dependencies(pc1_executor, subjects, install=[up, down, dependent], automatic=[aux]),
                publish_versioned_dependencies(
                    pc2_executor,
                    subjects,
                    install=[f"{aux}=1.0", f"{up}=1.0", f"{down}=3.0", dependent],
                    automatic=[aux, up, down],
                ),
            )
            before = await versions_and_manual_marks(pc2_executor, [up, down, aux])
            assert before == {up: ("1.0", False), down: ("3.0", False), aux: ("1.0", False)}, before

            await write_apt_sync_config(pc1_executor)
            decisions = {AptPackageItem(name=name, version="").item_id: Decision.APPLY for name in (up, down)}
            result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=600.0,
                login_shell=True,
            )
            assert result.success, f"the sync failed.\nstdout: {result.stdout}\nstderr: {result.stderr}"

            after = await versions_and_manual_marks(pc2_executor, [up, down, aux])
            assert after == {up: ("2.0", True), down: ("2.0", True), aux: ("2.0", False)}, (
                f"{after}\nstdout: {result.stdout}\nstderr: {result.stderr}"
            )
        finally:
            await cleanup_in_parallel(
                *(
                    remove_the_rival_candidate(
                        executor, subjects.repo_dir, subjects.list_filename, subjects.pin_filename
                    )
                    for executor in (pc1_executor, pc2_executor)
                )
            )


class TestARunWithNobodyToAsk:
    """Everything one non-interactive run says, refuses to do and still carries
    (`PKG-FR-NO-TERMINAL`, `PKG-FR-LOG-DECISIONS`, `PKG-FR-SNAP-DATA-BOUNDARY`,
    `PKG-FR-REGISTRY-CONSENT`, `PKG-FR-SNAP-SIDELOAD`, `PKG-FR-JOB-ORDER`).

    The premise every claim below shares is the run's own shape: no
    `PACKAGE_REVIEW_AUTOMATION_ENV`, and no TTY on stdin or stdout (the default for a command
    run through this fixture's plain SSH exec, which requests no pty). Such a run applies
    nothing anywhere and is the only run that PRINTS every review group, so the claims whose
    subject is legitimately the run's own output live here -- a `REPORT_ONLY` flatpak diff
    changes nothing anywhere, and an apt item the target's own apt cannot resolve is proven
    to have reached a review by the group that named it. The automation hook answers a review
    without ever printing it, so neither could be read from a run that used it.

    It is also the run in which `folder_sync`'s two boundaries are observable at all. Nobody
    is there to consent to the registry push, and nobody is there to approve the one snap
    install the data boundary needs declined, so what reaches pc2 of either is whatever the
    mirror carried and nothing else. `folder_sync` is configured LAST, after all four package
    jobs, because that is where it asks the target for the snap revision map and finds the
    registry it must not overwrite.

    What the unit tier cannot show about those two: it computes the snap exclusion from a
    revision map a test wrote into it and asserts the `--filter` argument built for the
    registry, but not where either comes from -- `folder_sync` asking the real target machine
    mid-run, after the package jobs have gone, and both arguments holding against real rsync
    over the directories these files actually live in.

    Both machines' real `~/snap` is set aside for the duration: the mirror deletes, so a
    hermetic tree is the only way the transfer's outcome is exactly what this test built.
    Nothing else the run reads lives under it, so the review-group claims are untouched by
    the substitution.
    """

    async def test_a_non_interactive_run_names_every_item_applies_none_and_mirrors_only_what_it_may(  # noqa: PLR0913, PLR0915, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """H162, J9, J12, J14, J37, J44, J49, J103, A30, J98, G28, E113, E115, K88, E49, F90,
        F93, J190 — and `PKG-FR-FLATPAK-REMOTE-DERIVED`'s `ORIGIN_MISMATCH` at VM level.

        What the run must SAY and must not APPLY, over four seeded divergences:

        - an apt package removed from pc2 and another promoted to manual there, so an item
          exists in each direction: nothing is applied, no permanent decision is recorded on
          either machine, both items are NAMED as declined, and the job itself is reported
          skipped;
        - an apt package pc1 installed from a `file:` repository pc2 has never heard of
          (`PKG-FR-APT-IDENTITY` class 3): the target's apt refuses to rehearse any transaction
          containing the name, and the whole run survives it -- proven by the review group
          that names the package rather than by a run that quietly dropped it;
        - the fixture flatpak installed on pc2 from the real Flathub with pc2's `flathub`
          then repointed at the beta repository's URL: both machines print the same origin
          NAME, so a comparison by name is provably blind to it and only `PKG-FR-FLATPAK-REMOTE-DERIVED`'s URL
          comparison can produce the finding, which is reported naming both vendors and
          converged by nothing;
        - one unowned `/opt` path on pc1 with no snippet of its own, so the unreproducible
          scan has a finding of its own and its refusal to name any part of the stock
          `/usr/local` skeleton is a real claim rather than a scan that found nothing.

        What the mirror that follows may and may not carry. The `~/snap` tree pc1 offers
        holds two apps, each answering one of the two shapes pc2's own `snap list` can give:

        - the first fixture snap, which pc2 is active at a revision of: that revision's data
          directory reaches pc2 and one for a revision no snapd anywhere has ever installed
          does not;
        - the second, removed from pc2 with `--purge` and left declined by this run: no
          revision directory of it reaches pc2 at all, while `~/snap/<app>/common`, which
          belongs to no revision, does -- the witness that the mirror reached the app's tree
          and the absence is the exclusion at work.

        The registry's own directory is mirrored too, with both machines holding registries
        that disagree -- one entry each, neither known to the other -- which is exactly the
        loss `PKG-FR-REGISTRY-CONSENT` exists to put a question in front of. pc2 ends the run
        holding its own registry entry for entry, and a file of pc1's own beside it arrives,
        which is what makes the registry's survival evidence about the exclusion rather than
        about a mirror that never covered the directory.

        pc1 also carries a sideloaded snap for the whole run. Both machines' complete
        `snap list` listings are compared across the run, so "the run does nothing about it"
        includes not installing it on pc2, not removing it from pc1, and not moving anything
        else while it is there. snapd's automatic refresh is paused on both machines
        throughout (the same timed `refresh.hold` a sync engages, restored exactly
        afterwards) so a background refresh cannot change a revision between the two listings
        and be read as the run's doing.

        This run is deliberately NOT a `--dry-run`. `PKG-FR-NO-TERMINAL` ends every package
        job before `apply()` when there is nobody to ask, which is the same protection for
        pc2 and the condition the printed groups above depend on; a rehearsal would add a
        second reason for the same silence and make neither observable, and would stop
        `folder_sync` transferring anything at all.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        uniq = uuid4().hex[:12]

        install_candidate = apt_subjects.install_direction[0]
        removal_candidate = await create_extra_on_target_apt_package(pc1_executor, pc2_executor)
        application, _version, scope, remote_name, source_url, ref = await flatpak_subject(pc1_executor)
        scope_flag = "--user" if scope == "user" else "--system"
        sudo = "sudo " if scope == "system" else ""
        witness_path = f"/opt/pcswitcher-it-scan-{uniq}"

        # The fixture's second remote supplies a real, differently-vendored URL, so nothing
        # here invents one. Both Flathub keyrings share a sha256 (measured,
        # vm-test-fixtures.sh), which is why the URL -- never a key digest -- is the whole
        # evidence.
        beta_url, _beta_options = await flatpak_remote_row(pc1_executor, FIXTURE_UNUSED_FLATPAK_REMOTE, scope)
        assert beta_url != source_url, (
            f"pc1's {remote_name} and {FIXTURE_UNUSED_FLATPAK_REMOTE} both report {source_url!r}, so no vendor "
            "divergence can be built from the fixture remotes "
            "(tests/integration/scripts/internal/vm-test-fixtures.sh)"
        )

        home, target_home = await asyncio.gather(home_dir(pc1_executor), home_dir(pc2_executor))
        assert target_home == home, (
            "the two machines' SSH users have different home directories, so `~/snap` and the registry's directory "
            "are not one path each to mirror"
        )
        snap_root = f"{home}/snap"
        registry_dir = f"{home}/{REGISTRY_DIR_RELPATH}"

        held_app, absent_app = await snap_subjects(pc1_executor, pc2_executor, count=2)
        # Three reads of two `snap list --all` outputs, taken at once.
        held_revision, absent_source_revision, absent_target_revision = await asyncio.gather(
            snap_revision(pc2_executor, held_app),
            snap_revision(pc1_executor, absent_app),
            snap_revision(pc2_executor, absent_app),
        )
        assert held_revision and absent_source_revision and absent_target_revision, (
            f"{held_app} and {absent_app} must both be installed on both machines"
        )
        stale_revision = str(int(held_revision) + 1000) if held_revision.isdigit() else f"{held_revision}0"

        held_marker = f"{snap_root}/{held_app}/{held_revision}/pcswitcher-it-{uniq}"
        stale_dir = f"{snap_root}/{held_app}/{stale_revision}"
        stale_marker = f"{stale_dir}/pcswitcher-it-{uniq}"
        absent_revision_dir = f"{snap_root}/{absent_app}/{absent_source_revision}"
        absent_revision_marker = f"{absent_revision_dir}/pcswitcher-it-{uniq}"
        common_marker = f"{snap_root}/{absent_app}/common/pcswitcher-it-{uniq}"

        sideload_name = f"pcswitcher-it-sideload-{uniq}"
        sideload_dir = f"/var/tmp/pcswitcher-it-sideload-{uniq}"

        source_path = f"/opt/pcswitcher-it-registry-source-{uniq}"
        source_item = unowned_item_id(source_path)
        target_path = f"/opt/pcswitcher-it-registry-target-{uniq}"
        target_item = unowned_item_id(target_path)
        target_body = f"# pc2's own snippet {uniq}"
        travelling = f"{registry_dir}/pcswitcher-it-{uniq}"

        pc1_prior_hold, pc2_prior_hold = await asyncio.gather(
            capture_system_refresh_hold(pc1_executor), capture_system_refresh_hold(pc2_executor)
        )

        unlocatable = repo_dir = list_filename = ""
        source_aside = target_aside = ""
        try:
            _ = await asyncio.gather(
                engage_system_refresh_hold(pc1_executor), engage_system_refresh_hold(pc2_executor)
            )

            # One apt transaction on each machine, run at once: they contend on nothing.
            _ = await asyncio.gather(
                ensure_installed_and_manual(pc1_executor, install_candidate),
                ensure_absent(pc2_executor, install_candidate),
            )

            # pc2 drops the snap this run must find absent while pc1 reads the base its
            # sideload will declare: one snapd each, and neither knows about the other.
            # `--purge` leaves snapd no snapshot behind, so removing it here costs the next
            # scenario an install (`snap_subjects`) and nothing more.
            purged, base = await asyncio.gather(
                pc2_executor.run_command(
                    f"sudo snap remove --purge {shlex.quote(absent_app)}", login_shell=False, timeout=180.0
                ),
                installed_base_snap(pc1_executor),
            )
            assert purged.success, f"could not remove {absent_app} from pc2: {purged.stderr}"
            assert await snap_revision(pc2_executor, absent_app) is None, (
                f"{absent_app} is still installed on pc2 after `snap remove --purge`, so pc2 holds a revision of it "
                "and this run cannot exercise the branch"
            )

            await create_sideloaded_snap(pc1_executor, sideload_dir, sideload_name, base)

            # pc1 builds and installs from its own repository while pc2 installs the ref this
            # test then diverges: different machines, different package managers, and neither
            # reads what the other writes. The repository's names are recorded here rather
            # than unpacked from the result, because the `finally` undeclares it from them and
            # a failure on pc2's side would otherwise leave it configured for the whole run.
            async def declare_on_the_source() -> None:
                nonlocal unlocatable, repo_dir, list_filename
                unlocatable, repo_dir, list_filename = await install_from_a_repo_the_target_lacks(pc1_executor)

            _, install = await finish_both(
                declare_on_the_source(),
                pc2_executor.run_command(
                    f"{sudo}flatpak install {scope_flag} --assumeyes --noninteractive "
                    f"{shlex.quote(remote_name)} {shlex.quote(ref)}",
                    login_shell=False,
                    timeout=600.0,
                ),
            )
            # The precondition, asserted rather than assumed: without it the run below proves
            # nothing, because a target that CAN resolve the name never had the defect.
            refused = await pc2_executor.run_command(
                f"apt-get --dry-run {install_args([unlocatable])}",
                login_shell=False,
                timeout=60.0,
            )
            assert not refused.success, (
                f"pc2 resolved {unlocatable}, so this run cannot exercise the class-3 path.\n"
                f"stdout: {refused.stdout}\nstderr: {refused.stderr}"
            )

            assert install.success, (
                f"failed to install {ref} on pc2 from {remote_name}, so the two machines never share the ref this "
                f"test diverges: {install.stderr}"
            )
            target_rows = [row for row in await flatpak_app_rows(pc2_executor) if row[4] == ref]
            assert target_rows, f"{ref} is not installed on pc2 after the install; there is no shared ref to diverge"
            assert target_rows[0][2] == remote_name, (
                f"pc2 reports origin {target_rows[0][2]!r} for {ref}, not {remote_name!r} -- the two machines must "
                "print the SAME origin name for the name comparison to be provably blind to this divergence"
            )
            repoint = await pc2_executor.run_command(
                f"{sudo}flatpak remote-modify {scope_flag} --url={shlex.quote(beta_url)} {shlex.quote(remote_name)}",
                login_shell=False,
                timeout=30.0,
            )
            assert repoint.success, f"failed to repoint pc2's {remote_name} at {beta_url}: {repoint.stderr}"
            target_url, _target_options = await flatpak_remote_row(pc2_executor, remote_name, scope)
            assert target_url != source_url, (
                f"pc2's {remote_name} still reports {target_url!r} after the repoint, so both machines' copies of "
                f"{ref} still come from one vendor and this run cannot exercise ORIGIN_MISMATCH"
            )

            # Captured AFTER the sideload and the purge, so what the run is held to is the
            # machines as it finds them, and set aside AFTER the capture so the sideload's own
            # `~/snap` entry travels with the rest of the real tree.
            pc1_listing_before, pc2_listing_before = await asyncio.gather(
                pc1_executor.run_command("snap list --all", login_shell=False, timeout=20.0),
                pc2_executor.run_command("snap list --all", login_shell=False, timeout=20.0),
            )
            pc1_snaps_before = parse_snap_list_names_revisions(pc1_listing_before.stdout)
            pc2_snaps_before = parse_snap_list_names_revisions(pc2_listing_before.stdout)
            assert pc1_snaps_before.get(sideload_name, "").startswith("x"), (
                f"pc1's {sideload_name} is at revision {pc1_snaps_before.get(sideload_name)!r}, not a sideloaded "
                "`x`-prefixed one, so this run cannot exercise the sideload branch"
            )
            assert sideload_name not in pc2_snaps_before, f"{sideload_name} is somehow already on pc2"

            # One machine at a time, deliberately: a failure here must still leave the machine
            # that succeeded holding a backup directory this test can name and put back.
            source_aside = await take_paths_aside(pc1_executor, [snap_root])
            target_aside = await take_paths_aside(pc2_executor, [snap_root])

            # `current` decides which revision dir the source offers at all; without it every
            # one of an app's revision dirs is excluded and the run below proves nothing.
            markers = (held_marker, stale_marker, absent_revision_marker, common_marker)
            build = "\n".join(
                ["set -eu"]
                + [f"mkdir --parents {shlex.quote(path.rsplit('/', 1)[0])}" for path in markers]
                + [f"printf %s {uniq} > {shlex.quote(path)}" for path in markers]
                + [
                    f"ln --symbolic --no-dereference --force {shlex.quote(revision)} "
                    f"{shlex.quote(f'{snap_root}/{app}/current')}"
                    for app, revision in ((held_app, held_revision), (absent_app, absent_source_revision))
                ]
            )
            built = await pc1_executor.run_command(build, login_shell=False, timeout=30.0)
            assert built.success, f"could not build the ~/snap fixture on pc1: {built.stderr}"

            # pc1 authors the registry entry the mirror must not carry and the two unowned
            # paths the scan must meet -- one with a snippet, one without -- while pc2 authors
            # the entry that has to survive. Neither machine reads the other's work.
            async def seed_the_source_scan() -> None:
                await create_unowned_marker(pc1_executor, source_path)
                await author_snippet(pc1_executor, source_item, source_path, f"touch /tmp/pcswitcher-it-{uniq}")
                await create_unowned_marker(pc1_executor, witness_path)

            _ = await asyncio.gather(
                seed_the_source_scan(),
                author_snippet(pc2_executor, target_item, target_path, target_body),
            )

            # `folder_sync` LAST: it asks the target for the snap revision map and for the
            # registry it must not overwrite, and both answers are only what they are once the
            # package jobs have gone (`PKG-FR-JOB-ORDER`).
            await write_package_sync_config(
                pc1_executor,
                extra_sections=folder_sync_section(snap_root, registry_dir),
                apt_sync=True,
                snap_sync=True,
                flatpak_sync=True,
                manual_deb_sync=True,
                manual_installs_sync=True,
                folder_sync=True,
            )
            seeded = await pc1_executor.run_command(
                f"printf %s {uniq} > {shlex.quote(travelling)}", login_shell=False, timeout=15.0
            )
            assert seeded.success, f"could not seed {travelling} on pc1: {seeded.stderr}"

            # Four reads that change nothing anywhere, taken at once.
            manual_before_result, flatpak_before, pc1_decision_before, pc2_decision_before = await asyncio.gather(
                pc2_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0),
                flatpak_app_rows(pc2_executor),
                decision_file_exists(pc1_executor, "apt"),
                decision_file_exists(pc2_executor, "apt"),
            )
            manual_before = nonblank_lines(manual_before_result.stdout)

            # No automation env prefix and no pty on this exec -- genuinely non-interactive
            # on both stdin and stdout, `PKG-FR-NO-TERMINAL`'s actual trigger condition.
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=900.0,
                login_shell=True,
            )
            assert sync_result.success, (
                "non-interactive sync unexpectedly failed (`PKG-FR-NO-TERMINAL`'s skip-all must not fail the job).\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            # The same four reads, again at once.
            manual_after_result, flatpak_after, pc1_decision_after, pc2_decision_after = await asyncio.gather(
                pc2_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0),
                flatpak_app_rows(pc2_executor),
                decision_file_exists(pc1_executor, "apt"),
                decision_file_exists(pc2_executor, "apt"),
            )
            manual_after = nonblank_lines(manual_after_result.stdout)
            assert manual_after == manual_before, (
                "non-interactive run changed pc2's apt-mark showmanual"
                " -- `PKG-FR-NO-TERMINAL` requires nothing applied"
            )
            assert flatpak_after == flatpak_before, (
                "the run changed pc2's installed refs; an ORIGIN_MISMATCH is reported and converged by nothing."
            )
            assert pc1_decision_after == pc1_decision_before, (
                "non-interactive run created/removed a decision file on pc1"
            )
            assert pc2_decision_after == pc2_decision_before, (
                "non-interactive run created/removed a decision file on pc2"
            )

            combined_output = sync_result.stdout + sync_result.stderr
            # A trailing space so the last finding on the line has the same right-hand
            # boundary as every other one (see the skeleton check below).
            collapsed = f"{collapse_run_output(combined_output)} "

            # `PKG-FR-LOG-DECISIONS` requires the run to NAME each item nobody could be asked
            # about, so a count would no longer say which ones were declined; and
            # `PKG-FR-NO-TERMINAL` requires the job itself to be reported skipped.
            for candidate, direction in ((install_candidate, "install"), (removal_candidate, "removal")):
                assert f"{UNASKED_ITEM_MARKER}{candidate} " in collapsed, (
                    f"{direction}-direction item {candidate} was not named as declined for this run.\n"
                    f"{combined_output}"
                )
            skipped_line = "Job Apt packages skipped: non-interactive run left every apt package review item undecided"
            assert skipped_line in collapsed, (
                f"the run did not report apt_sync as skipped (PKG-FR-NO-TERMINAL).\n{combined_output}"
            )
            # The same two skips again, read off the end-of-run block rather than the log
            # stream (`CORE-FR-SUMMARY`): the log line above says apt_sync was skipped when
            # it happened, the block says so in the summary a user reads at the end, and
            # only the block carries `install_on_target` — which every run in this module
            # skips, and which recorded no JobResult at all before it did.
            outcomes = job_outcome_statuses(combined_output)
            apt_outcome = outcomes.get(job_display_name("apt_sync"))
            assert apt_outcome == "skipped", (
                f"the outcome block reports apt_sync as {apt_outcome!r}.\n{combined_output}"
            )
            install_outcome = outcomes.get(job_display_name("install_on_target"))
            assert install_outcome == "skipped", (
                f"the outcome block reports install_on_target as {install_outcome!r}; the step "
                f"records a JobResult whether or not it runs.\n{combined_output}"
            )

            # The group panel's own title is the witness that the class-3 package reached a
            # review at all rather than being dropped to keep the run alive.
            assert "Install apt packages" in collapsed, (
                f"the run drew no apt install review group at all.\n{combined_output}"
            )
            assert f"install {unlocatable}" in collapsed, (
                f"{unlocatable} reached no review line, so the run survived by dropping it.\n{combined_output}"
            )
            assert "Unable to locate package" not in combined_output, (
                f"apt's plan-time refusal still surfaced as a run-level failure.\n{combined_output}"
            )

            # A report group is titled by its CAUSE (`sync_core._REPORT_TITLES`), so this
            # asserts the mismatch reached the ORIGIN_MISMATCH group specifically rather than
            # any report group at all. The discriminating pair: a VERSION_MISMATCH -- what
            # this diverged pair would produce if the vendor comparison missed -- names two
            # versions and no URL at all.
            assert "Installed from different remotes (flatpaks)" in collapsed, (
                f"the mismatch reached no origin-mismatch review group.\n{combined_output}"
            )
            assert ref in combined_output, f"the report does not name the ref {ref}.\n{combined_output}"
            assert source_url in combined_output, (
                f"the report does not name the source's vendor {source_url}.\n{combined_output}"
            )
            assert target_url in combined_output, (
                f"the report does not name the target's vendor {target_url}.\n{combined_output}"
            )

            assert f"{UNASKED_ITEM_MARKER}{witness_path} " in collapsed, (
                f"the scan did not name {witness_path}, so this run says nothing about what it names.\n"
                f"{combined_output}"
            )
            for stock in STOCK_DIRECTORIES:
                # The trailing space is the boundary: `/usr/local/bin` must not satisfy the
                # check for `/usr/local`.
                assert f"{UNASKED_ITEM_MARKER}{stock} " not in collapsed, (
                    f"the scan reported {stock}, a directory the distribution itself creates, so every user "
                    f"would be asked to write an install snippet for a stock directory on every run.\n"
                    f"{combined_output}"
                )

            assert await snap_revision(pc2_executor, absent_app) is None, (
                f"{absent_app} was installed on pc2 although nobody approved it, so pc2 holds a revision of it and "
                f"the absence below would prove nothing.\n{combined_output}"
            )

            listing = await pc2_executor.run_command(
                f"find {shlex.quote(snap_root)} -mindepth 1 | sort", login_shell=False, timeout=30.0
            )
            assert listing.success, f"could not read pc2's {snap_root}: {listing.stderr}"
            arrived = set(nonblank_lines(listing.stdout))

            assert held_marker in arrived, (
                f"{held_marker} did not reach pc2, which is itself active at revision {held_revision} of "
                f"{held_app}.\n{listing.stdout}"
            )
            assert not any(path == stale_dir or path.startswith(f"{stale_dir}/") for path in arrived), (
                f"a data directory for revision {stale_revision} of {held_app} exists on pc2, whose snapd is on "
                f"{held_revision} and never installed {stale_revision}.\n{listing.stdout}"
            )
            assert common_marker in arrived, (
                f"{common_marker} did not reach pc2, so the mirror never reached {absent_app}'s tree at all and the "
                f"absence of its revision directory says nothing.\n{listing.stdout}"
            )
            assert not any(
                path == absent_revision_dir or path.startswith(f"{absent_revision_dir}/") for path in arrived
            ), (
                f"a data directory for revision {absent_source_revision} of {absent_app} exists on pc2, whose snapd "
                f"holds no revision of that app at all.\n{listing.stdout}"
            )

            landed = await pc2_executor.run_command(f"cat {shlex.quote(travelling)}", login_shell=False, timeout=15.0)
            assert landed.success and landed.stdout.strip() == uniq, (
                f"{travelling} did not reach pc2, so the mirror never covered the directory the registry lives in "
                f"and the registry surviving below says nothing.\nstdout: {landed.stdout}\nstderr: {landed.stderr}"
            )
            entries = await SnippetRegistry(pc2_executor).load()
            assert source_item not in entries, (
                f"pc1's snippet for {source_path} is in pc2's registry although nobody was asked: the registry "
                f"reached pc2 without the question that is its only route.\nregistry holds: {sorted(entries)}"
            )
            assert set(entries) == {target_item}, (
                f"pc2's registry is no longer its own: it holds {sorted(entries)} rather than the single entry "
                f"{target_item} pc2 had before the run"
            )
            landed_body = entries[target_item].install_body
            assert landed_body == target_body, (
                f"pc2's own entry for {target_path} was overwritten: its body reads {landed_body!r} "
                f"rather than {target_body!r}"
            )

            pc1_listing_after, pc2_listing_after = await asyncio.gather(
                pc1_executor.run_command("snap list --all", login_shell=False, timeout=20.0),
                pc2_executor.run_command("snap list --all", login_shell=False, timeout=20.0),
            )
            pc1_snaps_after = parse_snap_list_names_revisions(pc1_listing_after.stdout)
            pc2_snaps_after = parse_snap_list_names_revisions(pc2_listing_after.stdout)
            assert pc1_snaps_after == pc1_snaps_before, (
                f"the run changed pc1's own snaps.\nbefore: {pc1_snaps_before}\nafter: {pc1_snaps_after}"
            )
            assert pc2_snaps_after == pc2_snaps_before, (
                f"the run changed pc2's snaps although nothing about them was approved.\n"
                f"before: {pc2_snaps_before}\nafter: {pc2_snaps_after}"
            )
        finally:

            async def clean_the_source() -> None:
                await remove_unowned_marker(pc1_executor, witness_path)
                await remove_unowned_marker(pc1_executor, source_path)
                if repo_dir:
                    await undeclare_local_repository(pc1_executor, repo_dir, list_filename)
                if source_aside:
                    await put_paths_back(pc1_executor, source_aside, [snap_root])
                await remove_sideloaded_snap(pc1_executor, sideload_dir, sideload_name)
                await restore_system_refresh_hold(pc1_executor, pc1_prior_hold)

            async def clean_the_target() -> None:
                # `restore_flatpak_target_baseline` re-adds with `--if-not-exists`, which
                # cannot repair a URL, so the repointed remote is deleted here first.
                await pc2_executor.run_command(
                    f"{sudo}flatpak uninstall {scope_flag} --assumeyes {shlex.quote(application)} || true; "
                    f"{sudo}flatpak remote-delete {scope_flag} --force {shlex.quote(remote_name)} || true",
                    login_shell=False,
                    timeout=120.0,
                )
                await restore_flatpak_target_baseline(pc2_executor)
                await restore_auto_marked_package(pc2_executor, removal_candidate)
                if target_aside:
                    await put_paths_back(pc2_executor, target_aside, [snap_root])
                await restore_system_refresh_hold(pc2_executor, pc2_prior_hold)

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestSkipAlwaysIsInertInBothRoles:
    """`PKG-FR-MACHINE-SPECIFIC`'s permanent skip, recorded once and then held against every later run, in both
    roles a machine can play.

    The ordinary review checkbox has no UI path to SKIP_ALWAYS yet for a regular item
    (`packages.review`'s own docstring: only the unreproducible items' three-way prompt and a
    hand-constructed `ReviewOutcome` reach it today) -- this drives it through the same
    `PACKAGE_REVIEW_AUTOMATION_ENV` hook every other test in this module uses, proving the
    underlying mechanism (`PackageSyncJob._record_permanent_skips`/`filter_inert`)
    independent of that UI gap.

    Two item shapes are recorded in the same first run: an ordinary apt package, which is
    source-held for the direction it was decided in, and a package installed straight from a
    `.deb`, which is unreproducible and therefore always source-held (`PKG-FR-MACHINE-SPECIFIC`). One shape is
    what the hook can already express and the other is what the real UI already offers, and
    the same three runs settle both (#216).

    The last of the three is this module's only run in which pc1 is the TARGET, which is what
    makes `PKG-FR-MACHINE-SPECIFIC`'s inertness observable from the other side of the same decision.

    A second, ordinary removal-direction item rides on the first two runs: pc2 has a package
    pc1 does not, declined in run 1 and approved in run 2. That is the same pair of runs,
    answered differently for one more item, and it is the only place in this suite where a
    run meets what the run before it declined.
    """

    async def test_a_recorded_skip_always_survives_a_forced_apply_in_either_direction(  # noqa: PLR0913, PLR0915, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """H125, H126, H166, N1, N2, G27, A54, H31, H114, N7 — `PKG-FR-MACHINE-SPECIFIC`'s permanent skip across
        three runs, and a removal-direction item declined by the first of them and approved by
        the second (`PKG-FR-SKIP-ONCE`'s own unticked group).

        Run 1 records SKIP_ALWAYS for both items and applies neither. The apt entry lands in
        pc1's apt decision file and the `.deb` entry in its manual one -- and that second
        entry is also the whole witness that a hand-installed package reached the review at
        all: SKIP_ALWAYS is recorded against an item only if the review presented it
        (`_finalize_unreproducible`), and `reset_pcswitcher_state` leaves pc1 holding no
        decision file before the run.

        What only a real apt can settle about that item: a package installed straight from a
        `.deb` has its INSTALLED version as its own candidate and no repository origin at
        all, so the detection rests on what apt genuinely prints for such a package rather
        than on policy output a test author composed. Nothing marks it manually installed
        either -- `dpkg --install` is the whole setup -- and the scan reads the INSTALLED set.

        Run 2 force-maps both items to APPLY in the same direction. If `PKG-FR-MACHINE-SPECIFIC`'s inertness
        holds, neither becomes a diff at all, so the mapping has nothing to attach to:
        proven by the apt package staying absent from pc2 despite being asked for, and by the
        `.deb` entry still reading SKIP_ALWAYS rather than being presented again.

        Run 3 reverses the roles. The decision lives on pc1, now the TARGET, and `PKG-FR-MACHINE-SPECIFIC`
        promises inertness there too -- so force-mapping the same apt item to APPLY (which,
        if a diff existed at all, would mean REMOVE, since pc1 genuinely still has the
        package) must still leave it untouched.

        A second apt package, seeded onto pc2 and off pc1, rides on runs 1 and 2 as an
        ordinary removal-direction item. Run 1 decides it SKIP_ONCE: it lands in its own
        unticked group (`PKG-FR-SKIP-ONCE`) and pc2 keeps the package, read off pc2's own `apt-mark
        showmanual`, which is the only thing that distinguishes "the item was offered and
        declined" from "the item was applied". Nothing is recorded for it either -- a
        skip-once leaves no trace, so pc2's apt decision file, which is where a removal's
        answer would be held (`PKG-FR-MACHINE-SPECIFIC`), names it nowhere.

        Run 2 approves the same item and pc2 loses the package. Two things follow from one
        outcome: the decline was a decision about that run rather than a deferral of the item
        (H31), and the item was diffed and offered again unchanged, which it could only be
        because run 1's decline left nothing behind to filter it out (H114, N7).

        `--allow-out-of-order` bypasses the unrelated W3 consecutive-push gate a second
        same-direction sync would otherwise trip (ADR-015) -- orthogonal to what this proves.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        candidate = apt_subjects.install_direction[0]
        apt_item_id = AptPackageItem(name=candidate, version="").item_id
        # The pinned subject for the other direction: pc2 has it and pc1 does not, so pc2 is
        # the machine that stands to lose it.
        removal = apt_subjects.removal_direction
        removal_item_id = AptPackageItem(name=removal, version="").item_id

        hand_deb = ""
        try:
            # Each machine's apt transactions stay ordered against each other and run
            # alongside the other machine's: two machines' apt work contends on nothing. The
            # hand-installed package's name is recorded as it arrives rather than unpacked
            # from the result, because the `finally` purges it by that name and a failure on
            # pc2's side would otherwise leave it installed.
            async def seed_the_source() -> None:
                nonlocal hand_deb
                await ensure_installed_and_manual(pc1_executor, candidate)
                await ensure_absent(pc1_executor, removal)
                hand_deb = await install_a_hand_downloaded_deb(pc1_executor)

            async def seed_the_target() -> None:
                await ensure_absent(pc2_executor, candidate)
                await ensure_installed_and_manual(pc2_executor, removal)

            _ = await finish_both(seed_the_source(), seed_the_target())
            deb_item_id = no_candidate_item_id(hand_deb)
            # The precondition, asserted rather than assumed: apt must name no repository for
            # the installed version, or the item this run is about was never detectable.
            policy = await pc1_executor.run_command(
                f"LC_ALL=C apt-cache policy {shlex.quote(hand_deb)}", login_shell=False, timeout=30.0
            )
            assert policy.success and "1.0" in policy.stdout, (
                f"apt says nothing about the hand-installed {hand_deb}.\n"
                f"stdout: {policy.stdout}\nstderr: {policy.stderr}"
            )
            assert "http" not in policy.stdout, (
                f"apt names a repository origin for the hand-installed {hand_deb}, so it is reproducible after all "
                f"and this run cannot exercise the branch.\n{policy.stdout}"
            )

            await write_package_sync_config(
                pc1_executor, apt_sync=True, manual_deb_sync=True, manual_installs_sync=True
            )

            # -- run 1: record, and decline the removal ----------------------------------
            skip_always = {
                apt_item_id: Decision.SKIP_ALWAYS,
                deb_item_id: Decision.SKIP_ALWAYS,
                removal_item_id: Decision.SKIP_ONCE,
            }
            first = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(skip_always)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=300.0,
                login_shell=True,
            )
            assert first.success, (
                f"skip-always run unexpectedly failed.\nstdout: {first.stdout}\nstderr: {first.stderr}"
            )

            apt_entries = await DecisionFile("apt", pc1_executor).load()
            assert apt_item_id in apt_entries, (
                f"{candidate} not recorded in pc1's apt decision file"
                " after a skip-always decision (`PKG-FR-MACHINE-SPECIFIC`)"
            )
            manual_entries = await DecisionFile("manual_deb", pc1_executor).load()
            assert deb_item_id in manual_entries, (
                f"{hand_deb} was never presented as an item needing an install snippet: no decision was recorded "
                f"for {deb_item_id} on pc1 although the review was answered SKIP_ALWAYS for it.\n"
                f"recorded: {sorted(manual_entries)}"
            )
            # The ownership split, at no cost: `manual_installs_sync` is enabled on this run
            # too, and a hand-installed `.deb` belongs to exactly one job now. Its own
            # decision file exists only if it claimed something, and the run must not name
            # the package as a finding of its own.
            assert not await decision_file_exists(pc1_executor, "manual_installs"), (
                "`manual_installs_sync` recorded a decision of its own on a run whose only unreproducible subject "
                "is a hand-installed .deb, which is `manual_deb_sync`'s to own"
            )
            assert f"{UNASKED_ITEM_MARKER}{hand_deb} " not in f"{collapse_run_output(first.stdout + first.stderr)} ", (
                f"{hand_deb} was also presented as an unowned-path finding, so the two jobs both claim it"
            )
            still_absent = await pc2_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0)
            pc2_manual_after_first = nonblank_lines(still_absent.stdout)
            assert candidate not in pc2_manual_after_first, "skip-always must not itself install the item"
            assert removal in pc2_manual_after_first, (
                f"{removal} was removed from pc2 although the run declined it -- a removal-direction item takes "
                "effect only when the user ticks it (`PKG-FR-SKIP-ONCE`)"
            )
            assert removal_item_id not in await DecisionFile("apt", pc2_executor).load(), (
                f"declining {removal} for this run recorded something on pc2, the machine a removal's answer is held "
                "on (`PKG-FR-MACHINE-SPECIFIC`) -- a skip-once must leave no trace at all"
            )

            # -- run 2: same direction, forced, and the declined removal approved --------
            force_apply = {
                apt_item_id: Decision.APPLY,
                deb_item_id: Decision.APPLY,
                removal_item_id: Decision.APPLY,
            }
            second = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(force_apply)} "
                "pc-switcher sync pc2 --yes --allow-first-sync --allow-out-of-order",
                timeout=300.0,
                login_shell=True,
            )
            assert second.success, (
                f"second sync unexpectedly failed.\nstdout: {second.stdout}\nstderr: {second.stderr}"
            )
            still_absent_2 = await pc2_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0)
            pc2_manual_after_second = nonblank_lines(still_absent_2.stdout)
            assert candidate not in pc2_manual_after_second, (
                f"{candidate} was installed on pc2 despite a source-held skip-always decision -- "
                "the item produced a diff when it should have been filtered out entirely (`PKG-FR-MACHINE-SPECIFIC`)"
            )
            assert removal not in pc2_manual_after_second, (
                f"{removal} is still on pc2 after being approved -- the item declined last run was not diffed and "
                "offered again, so the decline left a trace that filtered it out"
            )
            # A decision file holds nothing but skip-always entries, so the entry being
            # BYTE-IDENTICAL to run 1's -- `recorded_at` included -- is what says nobody
            # answered this item again.
            deb_entries_now = await DecisionFile("manual_deb", pc1_executor).load()
            assert deb_entries_now[deb_item_id] == manual_entries[deb_item_id], (
                f"{hand_deb}'s recorded decision was rewritten by the second run -- the item was presented again, "
                "when `PKG-FR-MACHINE-SPECIFIC` makes it inert"
            )

            # -- run 3: reversed roles ---------------------------------------------------
            await write_apt_sync_config(pc2_executor)
            reversed_decisions = {apt_item_id: Decision.APPLY}
            reversed_result = await pc2_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(reversed_decisions)} "
                "pc-switcher sync pc1 --yes --allow-first-sync --allow-out-of-order",
                timeout=300.0,
                login_shell=True,
            )
            assert reversed_result.success, (
                f"reversed sync unexpectedly failed.\n"
                f"stdout: {reversed_result.stdout}\nstderr: {reversed_result.stderr}"
            )
            pc1_manual_after = nonblank_lines(
                (await pc1_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0)).stdout
            )
            assert candidate in pc1_manual_after, (
                f"{candidate} was removed from pc1 despite a target-held skip-always decision -- "
                "the item produced a diff when it should have been filtered out entirely (`PKG-FR-MACHINE-SPECIFIC`)"
            )
        finally:
            if hand_deb:
                await pc1_executor.run_command(
                    f"sudo DEBIAN_FRONTEND=noninteractive dpkg --purge {shlex.quote(hand_deb)}",
                    login_shell=False,
                    timeout=120.0,
                )


class TestWhatARealRemovalTakesWithIt:
    """The claims whose only witness is a removal that has really run, on a machine that
    really had the thing removed.

    An unreferenced signing key, snapd's own pre-removal snapshot and the package apt's
    dependency resolution carries off with an approved one all come into being at the moment
    the transaction executes; none of them can be read off a plan, a rehearsal or a machine
    that never had the package. That premise is what the claims below share and what no
    converging install run can offer, so they take one sync between them (#216): four seeds,
    all on pc2, decided in one direction.
    """

    async def test_approved_removals_take_the_key_the_snapshot_and_only_the_approved_collateral(  # noqa: PLR0915
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """C63, C104, E36, E37, D37, D72 — One run, pc1 -> pc2, over everything pc2 has and
        pc1 does not:

        - a vendor repository file that exists only on pc2 is removed, and its signing key
          goes with it although the user decided only about the repository: once the
          repository file is gone nothing on pc2 references the key any more, and that count
          is taken after the deletion actually happened, which is why a real run is its only
          witness. apt's own account of which repositories it tried is the evidence, not its
          exit code -- `apt-get update` exits 0 when an index fails to fetch. While the pair
          exists apt prints an `Err:` line naming the unresolvable synthetic host, asserted
          BEFORE the run so its total absence afterwards is a real witness in both
          directions; the post-removal exit code is asserted too, for the failure the output
          check cannot see (an `/etc/apt` left syntactically unreadable);
        - a snap pc1 no longer has is removed from pc2 by an approved item, and `snap saved`
          on pc2 then lists a snapshot for it (`PKG-FR-SNAP-REMOVE-SNAPSHOT`). The subject is
          made target-only by removing it from pc1 with `--purge`, so pc1 keeps no snapshot
          of its own and the one found on pc2 can only be this run's, and it is given system
          data first: a snapshot of a snap that never held any is not the case the article is
          about;
        - two cascading pairs on pc2, each a manually-installed package whose approved
          removal would take a second, SKIPPED one with it. They carry the two answers to
          that one question. Answering "apply" removes both, past the apply-time guard, while
          the skipped candidate's OWN removal item stays skipped -- what was approved is the
          consequence, not the item. Answering "keep" leaves the approved removal unapplied
          rather than failing it, so both of that pair's packages survive and the run still
          succeeds. The two pairs stay independent inside one run because attribution is per
          candidate: each dependent is blamed on the base whose own rehearsed transaction
          reproduces it, so one answer cancels one base.

        Each cascade claim asserts the question was put in the REVIEW and not at the
        apply-time guard, by the words each writes: the review's own decision pass logs
        `reviewed <pkg> (report_only)`, while `LateCollateral` logs `reviewed <pkg>
        (collateral)`. Both answers would otherwise leave the same machine state whichever
        round asked. "Stop the sync" is the one answer not driven here -- it is not a
        `Decision` value at all (`packages.review` raises `SyncAbortedByUser` from the screen
        itself), so the automation hook cannot express it.

        Nothing here needs a removal candidate vetted against the machine's reverse
        dependencies: every apt package this run removes is one the test built, published and
        installed on pc2 itself.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        snap_name = (await snap_subjects(pc1_executor, pc2_executor, count=2))[1]
        # Three snapd reads across the two machines, taken at once.
        snap_source_revision, snap_target_revision, saved_before = await asyncio.gather(
            snap_revision(pc1_executor, snap_name),
            snap_revision(pc2_executor, snap_name),
            snap_saved_rows(pc2_executor),
        )
        assert snap_source_revision and snap_target_revision, f"{snap_name} is not installed on both machines"
        snapshot_sets_before = {set_id for set_id, _snap in saved_before}

        uniq = uuid4().hex[:12]
        snap_data_file = f"/var/snap/{snap_name}/common/pcswitcher-it-{uniq}"

        source_filename = key_filename = ""
        # Appended to as each pair lands, so the `finally` can undeclare a repository even
        # when the second pair's build is what failed.
        published_pairs: list[tuple[str, str, str, str]] = []
        try:
            source_filename, key_filename = await create_synthetic_repo_and_key(pc2_executor)
            source_dest = f"{APT_SOURCES_DIR}/{source_filename}"
            key_dest = f"{APT_KEYRINGS_DIR}/{key_filename}"
            broken_update = await apt_get_update(pc2_executor)
            reached_for_repo = apt_update_lines_naming(broken_update, SYNTHETIC_REPO_HOST)
            assert any(line.startswith("Err:") for line in reached_for_repo), (
                f"pc2's `apt-get update` reported no `Err:` line naming {SYNTHETIC_REPO_HOST} while the "
                "unreachable synthetic repo was configured, so apt is not actually reaching for that repo and its "
                "absence from the post-removal run below would prove nothing.\n"
                f"lines naming the host: {reached_for_repo}\n"
                f"stdout: {broken_update.stdout}\nstderr: {broken_update.stderr}"
            )

            seeded = await pc2_executor.run_command(
                f"sudo mkdir --parents {shlex.quote(f'/var/snap/{snap_name}/common')} && "
                f"printf %s pcswitcher-it-{uniq} | sudo tee {shlex.quote(snap_data_file)} > /dev/null",
                login_shell=False,
                timeout=30.0,
            )
            assert seeded.success, f"could not give {snap_name} data on pc2 to snapshot: {seeded.stderr}"

            # pc1 gives up the snap while pc2 builds and installs both cascading pairs: one
            # machine's snapd against the other's apt, neither reading the other's work. The
            # two pairs are built one after the other because they are apt transactions on the
            # same machine. Each is recorded as it arrives rather than unpacked from the
            # result, because the `finally` undeclares its repository from it and a failure on
            # pc1's side would otherwise leave that repository configured for the whole run.
            async def publish_on_the_target() -> tuple[tuple[str, str, str, str], tuple[str, str, str, str]]:
                published_pairs.append(await publish_a_cascading_pair(pc2_executor))
                published_pairs.append(await publish_a_cascading_pair(pc2_executor))
                return published_pairs[0], published_pairs[1]

            purged, published = await finish_both(
                pc1_executor.run_command(
                    f"sudo snap remove --purge {shlex.quote(snap_name)}", login_shell=False, timeout=180.0
                ),
                publish_on_the_target(),
            )
            assert purged.success, f"Failed to remove {snap_name} from pc1: {purged.stderr}"
            (removed_base, removed_dependent, _, _), (kept_base, kept_dependent, _, _) = published

            await write_package_sync_config(pc1_executor, apt_sync=True, snap_sync=True)

            decisions = {
                f"apt:source:{source_filename}": Decision.APPLY,
                f"snap:{snap_name}": Decision.APPLY,
                AptPackageItem(name=removed_base, version="").item_id: Decision.APPLY,
                AptPackageItem(name=removed_dependent, version="").item_id: Decision.SKIP_ONCE,
                collateral_removal_item_id(removed_dependent): Decision.APPLY,
                AptPackageItem(name=kept_base, version="").item_id: Decision.APPLY,
                AptPackageItem(name=kept_dependent, version="").item_id: Decision.SKIP_ONCE,
                collateral_removal_item_id(kept_dependent): Decision.SKIP_ONCE,
            }
            removals = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=600.0,
                login_shell=True,
            )
            assert removals.success, (
                "keeping a collateral package must leave the change that causes it unapplied, not fail the run.\n"
                f"exit {removals.exit_code}\nstdout: {removals.stdout}\nstderr: {removals.stderr}"
            )

            gone = await pc2_executor.run_command(
                f"test ! -e {shlex.quote(source_dest)} && test ! -e {shlex.quote(key_dest)}",
                login_shell=False,
                timeout=10.0,
            )
            assert gone.success, (
                f"{source_filename} and/or {key_filename} still present under /etc/apt on pc2 after the repository "
                f"removal was approved -- the key it left unreferenced was not collected.\n"
                f"stdout: {removals.stdout}\nstderr: {removals.stderr}"
            )
            working_update = await apt_get_update(pc2_executor)
            still_reaching = apt_update_lines_naming(working_update, SYNTHETIC_REPO_HOST)
            assert not still_reaching, (
                f"pc2's `apt-get update` still names {SYNTHETIC_REPO_HOST} after the repo file and its key were "
                "removed -- apt is still configured with the repository, so the pair did not actually leave "
                f"/etc/apt.\nlines naming the host: {still_reaching}\n"
                f"stdout: {working_update.stdout}\nstderr: {working_update.stderr}"
            )
            assert working_update.success, (
                "pc2's `apt-get update` exits non-zero after the repo file and its key were removed -- /etc/apt was "
                f"left unreadable.\nstdout: {working_update.stdout}\nstderr: {working_update.stderr}"
            )

            snap_still_there = await pc2_executor.run_command(
                f"snap list {shlex.quote(snap_name)}", login_shell=False, timeout=15.0
            )
            assert not snap_still_there.success, (
                f"{snap_name} is still installed on pc2, so no removal happened and the snapshot check below would "
                f"say nothing.\n{snap_still_there.stdout}"
            )
            saved = await snap_saved_rows(pc2_executor)
            assert any(snap == snap_name for _set_id, snap in saved), (
                f"snapd kept no snapshot for {snap_name} after the sync removed it from pc2 — the removal took the "
                f"machine's data with it.\nsnap saved: {saved}"
            )

            target_installed = parse_dpkg_installed(
                (
                    await pc2_executor.run_command(
                        "dpkg-query --show --showformat='${Package}\\t${Status}\\n'", login_shell=False, timeout=20.0
                    )
                ).stdout
            )
            assert removed_base not in target_installed, (
                f"{removed_base}'s approved removal did not run after the collateral approval"
            )
            assert removed_dependent not in target_installed, (
                f"{removed_dependent} survived a removal the user approved -- the apply-time guard refused an "
                "approved consequence"
            )
            assert kept_dependent in target_installed, (
                f"{kept_dependent} was removed from pc2 although the user kept it at the collateral question"
            )
            assert kept_base in target_installed, (
                f"{kept_base}'s approved removal still ran after {kept_dependent} was kept -- keeping a collateral "
                "package must cancel the change that causes it"
            )

            collapsed = collapse_run_output(removals.stdout + removals.stderr)
            assert f"reviewed {removed_dependent} (report_only): applied" in collapsed, (
                f"the approval for {removed_dependent} was never recorded against a collateral item in the review.\n"
                f"stdout: {removals.stdout}\nstderr: {removals.stderr}"
            )
            assert f"reviewed {kept_dependent} (report_only): skipped this run" in collapsed, (
                f"{kept_dependent} was never put to the user as a collateral question in the review.\n"
                f"stdout: {removals.stdout}\nstderr: {removals.stderr}"
            )
            for dependent in (removed_dependent, kept_dependent):
                assert f"reviewed {dependent} (collateral)" not in collapsed, (
                    f"{dependent} was asked about at the apply-time guard instead of in the review's second round"
                )
            assert (
                f"reviewed {removed_dependent} ({SYNTHETIC_PACKAGE_VERSION}) (remove): skipped this run" in collapsed
            ), (
                f"{removed_dependent}'s own removal item did not stay skipped -- the approval answered the "
                f"consequence, not the item.\nstdout: {removals.stdout}\nstderr: {removals.stderr}"
            )
        finally:
            # pc2 alone: every seed this test made lives there, and the run never had a
            # direction in which one of them could reach pc1.
            for _base, _dependent, repo_dir, list_filename in published_pairs:
                await undeclare_local_repository(pc2_executor, repo_dir, list_filename)
            for set_id, snap in await snap_saved_rows(pc2_executor):
                if snap == snap_name and set_id not in snapshot_sets_before:
                    await pc2_executor.run_command(
                        f"sudo snap forget {shlex.quote(set_id)}", login_shell=False, timeout=60.0
                    )
            leftovers = " ".join(
                shlex.quote(path)
                for path in (
                    snap_data_file,
                    f"{APT_SOURCES_DIR}/{source_filename}" if source_filename else "",
                    f"{APT_KEYRINGS_DIR}/{key_filename}" if key_filename else "",
                )
                if path
            )
            await pc2_executor.run_command(f"sudo rm --force {leftovers}", login_shell=False, timeout=15.0)


class TestAFailureCostsItsOwnItemAndNothingElse:
    """`PKG-FR-OUTCOME-FAILED`, `PKG-FR-JOB-INDEPENDENCE`, `PKG-FR-MANUAL-FAIL-ITEM` and
    `PKG-FR-SNAP-FAIL-ITEM` in the one run that can show all four: a snippet its target
    refuses, a snap install its target's snapd cannot carry out, and every item and job
    ordered after either still reviewing and converging its own diff.

    A run that FAILS is what all three need, and no converging run can be one, so this keeps
    a sync. The two defect states share it because they cannot mask each other: they are at
    different scales in different jobs, one a snippet's exit code inside
    `manual_installs_sync` and the other snapd's own refusal inside `snap_sync`, and each has
    its own witness on pc2. Neither failure can produce the other's evidence, so a run
    carrying both still says which one broke.

    The failing snippet has to come FIRST for the job-scale claim to mean anything: a job
    that fails last leaves the others' work intact whatever the orchestrator does, and an
    item that fails last says nothing about the item after it. Jobs run in the order the
    config names them (`_discover_and_validate_jobs` iterates `sync_jobs` as written), so
    `manual_installs_sync` is written first, then `apt_sync`, `snap_sync` and
    `flatpak_sync`; within the first, `_scan_unowned_installs` sorts its findings
    alphabetically by path, which is what
    places the failing snippet strictly BETWEEN the two that install something
    (`CONTINUE_TEST_MARKERS`, a < b < c).

    Both failures must genuinely reach the converge path. A package name that resolves to
    nothing is classified REPO_UNAVAILABLE/REPORT_ONLY (plan 02-05) and short-circuits before
    ever touching the target, so it would prove nothing about `PKG-FR-OUTCOME-FAILED` -- hence a snippet that
    deliberately exits non-zero. The snap failure is real snapd's, not a mock's: pc2 is put
    offline as far as the store is concerned (`snap set system store.access=offline`), which
    is precisely the split `PKG-FR-SNAP-FAIL-ITEM` needs -- an install has to reach the store
    and a removal does not.
    """

    async def test_the_item_after_a_failure_and_the_jobs_after_its_job_all_still_land(  # noqa: PLR0913, PLR0915, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """J20, J26, J34, H12, K20, N22, E53, J191, G86 — All four package jobs enabled, and
        two deliberate defects among them.

        `manual_installs_sync` runs first, holding three approved snippets: two that
        genuinely `apt-get install` a real package and, between them, one that exits 42.
        `snap_sync` runs third, holding two approved items on a machine whose store is
        unreachable -- an install, which needs the store, and a removal, which does not.
        Ordering inside it is what makes "the rest still landed" a real claim rather than an
        accident: `_diff_snap_items` walks the SOURCE's snaps before the target-only ones, so
        the install is converged before the removal, and the install is the item that fails.

        The sync's own exit code is non-zero -- the orchestrator derives it from job results,
        not from whether an exception propagated (`_summarize_job_outcomes`) -- and the
        snippet's stderr is named once against its own item.

        The witnesses are pc2's own package managers, as everywhere else in this module. The
        snippet ordered AFTER the failing one installed its package, which is `PKG-FR-OUTCOME-FAILED`'s
        "continue, collect, report" promise. The apt package is back in `apt-mark showmanual`
        and the snap removal ordered after the failed install has taken its snap off `snap
        list`, each of which could only happen if that manager reviewed its own diff and then
        applied it, after the run had already failed a job -- which is also how each manager
        settling its OWN review before its OWN mutation is carried here: no inter-manager
        ordering is asserted and no run-log line is scraped for it.

        `flatpak_sync` is enabled last and left unanswered: this run's claim is about four
        jobs being enabled together, and a job whose items are all declined still plans,
        reviews and reports -- it just converges nothing, which is why nothing is asserted
        about it.

        Both snap subjects are fixture snaps, made divergent by removing one from each
        machine with `--purge` (no snapshot to clean up afterwards). Neither is put back:
        every scenario that wants a fixture snap converges to it itself (`snap_subjects`), so
        what this one leaves removed costs the next one an install only if it needs one.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        snippet_first, snippet_second, apt_candidate = apt_subjects.install_direction
        # Resolved before the store goes offline: converging them needs it.
        removal_subject, install_subject = await snap_subjects(pc1_executor, pc2_executor, count=2)
        # The two revisions the run acts on, read at once. The other two are irrelevant: this
        # test purges them.
        install_revision, removal_revision = await asyncio.gather(
            snap_revision(pc1_executor, install_subject), snap_revision(pc2_executor, removal_subject)
        )
        assert install_revision, f"{install_subject} is not installed on pc1, so there is no install to fail"
        assert removal_revision, f"{removal_subject} is not installed on pc2, so there is no removal to land"

        store_offline = False
        try:
            # One chain per machine, run at once: three apt transactions and one snapd
            # removal on each side, which serialise on their own machine's locks and on
            # nothing else (#216).
            async def seed_the_source() -> None:
                for subject in apt_subjects.install_direction:
                    await ensure_installed_and_manual(pc1_executor, subject)
                purged = await pc1_executor.run_command(
                    f"sudo snap remove --purge {shlex.quote(removal_subject)}", login_shell=False, timeout=180.0
                )
                assert purged.success, f"Failed to remove {removal_subject} from pc1: {purged.stderr}"

            async def seed_the_target() -> None:
                for subject in apt_subjects.install_direction:
                    await ensure_absent(pc2_executor, subject)
                purged = await pc2_executor.run_command(
                    f"sudo snap remove --purge {shlex.quote(install_subject)}", login_shell=False, timeout=180.0
                )
                assert purged.success, f"Failed to remove {install_subject} from pc2: {purged.stderr}"

            _ = await finish_both(seed_the_source(), seed_the_target())

            offline = await pc2_executor.run_command(SNAP_STORE_OFFLINE_CMD, login_shell=False, timeout=60.0)
            assert offline.success, (
                f"`{SNAP_STORE_OFFLINE_CMD}` failed, so pc2's snapd cannot be made to refuse an install and this "
                f"run has no per-item failure to observe: {offline.stderr}"
            )
            store_offline = True
            # The precondition, asserted rather than assumed: a store pc2 can still reach
            # would install the snap and leave nothing to fail.
            reachable = await pc2_executor.run_command(
                f"snap info {shlex.quote(install_subject)}", login_shell=False, timeout=60.0
            )
            assert not reachable.success, (
                f"pc2 still reaches the store for {install_subject}, so the install below would succeed.\n"
                f"stdout: {reachable.stdout}\nstderr: {reachable.stderr}"
            )

            for path in CONTINUE_TEST_MARKERS:
                await create_unowned_marker(pc1_executor, path)

            item_id_first = unowned_item_id(CONTINUE_TEST_MARKER_INSTALL_FIRST)
            item_id_fail = unowned_item_id(CONTINUE_TEST_MARKER_FAIL)
            item_id_second = unowned_item_id(CONTINUE_TEST_MARKER_INSTALL_SECOND)
            await author_snippet(
                pc1_executor,
                item_id_first,
                CONTINUE_TEST_MARKER_INSTALL_FIRST,
                f"sudo DEBIAN_FRONTEND=noninteractive apt-get install --assume-yes {shlex.quote(snippet_first)}",
            )
            await author_snippet(
                pc1_executor,
                item_id_fail,
                CONTINUE_TEST_MARKER_FAIL,
                f'echo "{DELIBERATE_FAILURE_MESSAGE}" >&2; exit 42',
            )
            await author_snippet(
                pc1_executor,
                item_id_second,
                CONTINUE_TEST_MARKER_INSTALL_SECOND,
                f"sudo DEBIAN_FRONTEND=noninteractive apt-get install --assume-yes {shlex.quote(snippet_second)}",
            )

            # Written in execution order: the failing job first, then the job whose work must
            # survive it, then the job with a failing item of its own, then the one left
            # unanswered.
            await write_package_sync_config(
                pc1_executor,
                manual_installs_sync=True,
                apt_sync=True,
                snap_sync=True,
                flatpak_sync=True,
            )

            decisions = {
                item_id_first: Decision.APPLY,
                item_id_fail: Decision.APPLY,
                item_id_second: Decision.APPLY,
                AptPackageItem(name=apt_candidate, version="").item_id: Decision.APPLY,
                f"snap:{install_subject}": Decision.APPLY,
                f"snap:{removal_subject}": Decision.APPLY,
            }
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=600.0,
                login_shell=True,
            )
            assert not sync_result.success, (
                "a run with a failed item and a failed job must exit non-zero"
                " (`PKG-FR-OUTCOME-FAILED`).\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            # Read before pc2's managers are: a non-zero exit says the run failed, not that it
            # reached the two items this test fails deliberately. A run that ended earlier -- a
            # validate() abort, say -- satisfies the exit code and then fails every package
            # assertion below, which reads as a job misbehaving rather than as a run that never
            # started one.
            collapsed = collapse_run_output(sync_result.stdout + sync_result.stderr)
            assert DELIBERATE_FAILURE_MESSAGE in sync_result.stdout + sync_result.stderr, (
                "the run failed, but not on this test's deliberate snippet -- it ended before reaching it.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            assert "1 snap failed" in collapsed, (
                f"the run did not report exactly one failed snap item.\n{sync_result.stdout}\n{sync_result.stderr}"
            )

            # The end-of-run block over a run that ended two ways at once (`CORE-FR-SUMMARY`):
            # the failed job and, in the same block, the jobs whose approved work landed
            # anyway. A block that named only the failure would read as "the run failed" and
            # lose exactly what `PKG-FR-OUTCOME-FAILED` promises.
            #
            # `manual_installs_sync` succeeds despite its refused snippet: a body on record
            # that exits non-zero is offered for correction, and this run has nobody to write
            # one, so the item is left unapplied and counted as neither applied nor failed
            # (`PKG-FR-MANUAL-FAIL-ITEM`). `snap_sync`'s failure is snapd's own refusal, which
            # no snippet retry covers, so it is the job that ends the run non-zero.
            outcomes = job_outcome_statuses(sync_result.stdout + sync_result.stderr)
            assert (
                outcomes.get(job_display_name("manual_installs_sync")),
                outcomes.get(job_display_name("snap_sync")),
                outcomes.get(job_display_name("apt_sync")),
            ) == (
                "success",
                "failed",
                "success",
            ), (
                f"the outcome block does not report the failed job beside the ones that succeeded: {outcomes}.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            assert collapsed.count("Job outcomes:") == 1, (
                f"the run printed the outcome block {collapsed.count('Job outcomes:')} times; the CLI must no longer "
                f"print a second list of failures.\n{sync_result.stdout}\n{sync_result.stderr}"
            )

            after_lines = nonblank_lines(
                (await pc2_executor.run_command("apt-mark showmanual", login_shell=False, timeout=15.0)).stdout
            )
            assert snippet_first in after_lines, f"{snippet_first} (before the failing item) not installed on pc2"
            assert snippet_second in after_lines, (
                f"{snippet_second} (after the failing item) not installed on pc2 -- "
                "`PKG-FR-OUTCOME-FAILED`'s 'continue, collect, report' promise did not hold"
            )
            assert apt_candidate in after_lines, (
                f"{apt_candidate} not reinstalled on pc2 -- apt_sync's approved work did not survive the earlier "
                "job's failure (PKG-FR-JOB-INDEPENDENCE)"
            )

            # Two read-only listings on the same machine, taken at once.
            failed_item, landed_item = await asyncio.gather(
                pc2_executor.run_command(f"snap list {shlex.quote(install_subject)}", login_shell=False, timeout=15.0),
                pc2_executor.run_command(f"snap list {shlex.quote(removal_subject)}", login_shell=False, timeout=15.0),
            )
            assert not failed_item.success, (
                f"{install_subject} was installed on pc2 although its store is unreachable, so nothing failed and "
                f"this run proves nothing.\n{failed_item.stdout}"
            )
            assert not landed_item.success, (
                f"{removal_subject} is still on pc2: the snap item ordered after the failing one was never "
                f"converged.\nstdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
        finally:

            async def clean_the_source() -> None:
                for path in CONTINUE_TEST_MARKERS:
                    await remove_unowned_marker(pc1_executor, path)

            async def clean_the_target() -> None:
                for path in CONTINUE_TEST_MARKERS:
                    await remove_unowned_marker(pc2_executor, path)
                if store_offline:
                    restored = await pc2_executor.run_command(SNAP_STORE_ONLINE_CMD, login_shell=False, timeout=60.0)
                    if not restored.success:
                        print(f"[cleanup] failed to put pc2's snapd back online: {restored.stderr}")

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestTheESMAttachmentGateOnVMs:
    """`PKG-FR-DISTRO-FILES` at VM level: a source carrying the two `ubuntu-esm-*` sources and a
    target with no Ubuntu Pro attachment.

    Only the SKIP arm is testable here, and that is a statement about the fixtures, not a
    gap in the gate: `pro attach` needs the user's own subscription token from their Pro
    dashboard or an interactive browser short-code flow, a machine's credentials are not
    transferable, and putting a subscription token in CI would violate the project's
    secrets rule. Both VMs are therefore permanently unattached — which is exactly the
    machine this test needs, and is why nothing here is skipped or discovered: the test
    puts both machines in the state the gate needs and restores them in a `finally`.

    It keeps a sync of its own because the gate costs the WHOLE apt job: no converging run
    can carry it, since a skipped apt_sync converges nothing at all.

    What only a VM can prove: that the skip costs the WHOLE job. `/etc/apt/preferences.d`
    always-syncs with no derivation predicate, so an implementation that withheld only the
    two sources would still put the source's pin on the target — visible here as a file on
    pc2, and invisible to any mocked-executor unit test. That pin is the uuid-suffixed
    synthetic one, not `ubuntu-pro-esm-apps`: `ubuntu-pro-client` SHIPS
    `/etc/apt/preferences.d/ubuntu-pro-esm-apps` and `-esm-infra` (`dpkg -L`, measured on
    both VMs) whether or not the machine is attached, so the real ESM pins are byte-identical
    on source and target and can never be a pending write to witness anything with.
    """

    async def test_an_unattached_target_skips_apt_sync_and_leaves_etc_apt_untouched(
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """H54, J10, N18, C135."""
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        esm_dests = [f"{APT_SOURCES_DIR}/{name}" for name in ESM_SOURCE_BODIES]
        source_aside = ""
        target_aside = ""
        pin_dest = ""
        try:
            # Both machines are PUT in the state the gate needs rather than asked to be in
            # it already: pc2 carrying neither file — a target copy with the source's digest
            # is not a pending write, so the gate would never fire — and pc1 carrying both
            # with the bodies below, whatever either machine came with.
            target_aside = await take_paths_aside(pc2_executor, esm_dests)
            source_aside = await take_paths_aside(pc1_executor, esm_dests)
            writes = [
                f"printf %s {shlex.quote(body)} | sudo tee {shlex.quote(f'{APT_SOURCES_DIR}/{name}')} > /dev/null"
                for name, body in ESM_SOURCE_BODIES.items()
            ]
            created = await pc1_executor.run_command(" && ".join(writes), login_shell=False, timeout=20.0)
            assert created.success, f"Failed to create the ESM sources on pc1: {created.stderr}"

            pin_dest = f"{APT_PREFERENCES_DIR}/{await create_synthetic_pin(pc1_executor)}"

            # snap_sync runs after apt_sync and is the evidence that a skip is not an abort.
            await write_package_sync_config(pc1_executor, apt_sync=True, snap_sync=True)

            # No automation env and no pty: `ask_gate` finds no TTY, which is the
            # non-interactive path the user ruled must skip the whole job.
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=300.0,
                login_shell=True,
            )
            assert sync_result.success, (
                f"a skipped job must not fail the run.\nstdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            combined_output = sync_result.stdout + sync_result.stderr
            assert "Job Apt packages skipped:" in combined_output, (
                f"apt_sync was not reported as skipped.\n{combined_output}"
            )
            for name in ESM_SOURCE_BODIES:
                assert name in combined_output, f"the skip reason does not name {name}.\n{combined_output}"
            assert "snap_sync" in combined_output, (
                f"the job after apt_sync did not run — a skip must not abort the sync.\n{combined_output}"
            )

            # The load-bearing assertion: pc2's /etc/apt is exactly as it was, the PIN
            # included. A gate that withheld only the two sources would leave the pin here.
            untouched = await pc2_executor.run_command(
                " && ".join(f"test ! -e {shlex.quote(path)}" for path in (*esm_dests, pin_dest)),
                login_shell=False,
                timeout=10.0,
            )
            assert untouched.success, (
                "a skipped apt_sync still wrote to pc2's /etc/apt — the whole job must leave it as it was"
            )
        finally:
            # uuid-suffixed, so this can never name a file either machine came with.
            cleanup = shlex.quote(pin_dest)

            async def clean_the_source() -> None:
                if pin_dest:
                    await pc1_executor.run_command(f"sudo rm --force {cleanup}", login_shell=False, timeout=15.0)
                if source_aside:
                    await put_paths_back(pc1_executor, source_aside, esm_dests)

            async def clean_the_target() -> None:
                if pin_dest:
                    await pc2_executor.run_command(f"sudo rm --force {cleanup}", login_shell=False, timeout=15.0)
                if target_aside:
                    await put_paths_back(pc2_executor, target_aside, esm_dests)

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestTheCommandLineAnswersOneDirectionOfTheReview:
    """`PKG-FR-APPLY-FLAGS` and its three companions, over a run with no terminal at all.

    The flags are the only way to answer a package review without a person, and every unit
    test of them asserts against the `ReviewPolicy` object. What only a real run settles is
    that the answer reaches real package managers on a real machine with no TTY: the policy
    is consulted BEFORE the automation-environment hook and before the TTY test, so a run
    driven by `PACKAGE_REVIEW_AUTOMATION_ENV` — which is how every other test in this module
    answers a review — would exercise the hook and say nothing about the flags.

    Two divergences in opposite directions, so one flag can be seen answering one of them
    and leaving the other exactly as a run with nobody to ask would. Both syncs are
    genuinely non-interactive: no pty, no automation variable.
    """

    async def test_the_install_flag_converges_installs_leaves_removals_and_records_no_mark(  # noqa: PLR0913, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """H219, H220, H234, H239, H221, H222 — one flag answers one direction on a machine
        with no terminal, then both flags answer both.

        Run 1 passes `--apply-package-installs` only. The install lands on pc2 and the
        removal does not: it is named as declined for this run, which is what the ordinary
        no-terminal path does with a group nobody answered — so the flag's scope is read off
        pc2's own apt rather than off the policy object. Neither machine ends the run with a
        decision file, which is the flag never answering permanently: an unattended run may
        not declare an item specific to a machine.

        `apt_sync` reports success rather than skipped, read off the end-of-run block. That
        distinction is the whole of `PKG-FR-APPLY-FLAGS-OUTCOME` and exists nowhere else: a
        no-terminal run that converged what it was told to is not the same as one that could
        not be asked.

        Run 2 adds `--apply-package-removals` over the pair run 1 left, and pc2 loses the
        removal subject. `--allow-out-of-order` bypasses the unrelated consecutive-push gate
        (ADR-015).
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        install_candidate = apt_subjects.install_direction[0]
        removal_candidate = apt_subjects.removal_direction

        async def pc2_installed() -> set[str]:
            result = await pc2_executor.run_command(
                "dpkg-query --show --showformat='${Package}\\t${Status}\\n'", login_shell=False, timeout=20.0
            )
            return parse_dpkg_installed(result.stdout)

        async def sync_with(flags: str) -> CommandResult:
            """One genuinely non-interactive run: no pty on the exec, no automation variable."""
            return await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} pc-switcher sync pc2 --yes {flags}",
                timeout=300.0,
                login_shell=True,
            )

        # One divergence in each direction, one chain per machine, run at once.
        async def seed_the_source() -> None:
            await ensure_installed_and_manual(pc1_executor, install_candidate)
            await ensure_absent(pc1_executor, removal_candidate)

        async def seed_the_target() -> None:
            await ensure_absent(pc2_executor, install_candidate)
            await ensure_installed_and_manual(pc2_executor, removal_candidate)

        _ = await finish_both(seed_the_source(), seed_the_target())
        before = await pc2_installed()
        assert install_candidate not in before and removal_candidate in before, (
            f"pc2 does not hold the two divergences this scenario needs ({install_candidate} absent, "
            f"{removal_candidate} present), so neither flag has anything to answer"
        )

        await write_apt_sync_config(pc1_executor)
        first = await sync_with("--allow-first-sync --apply-package-installs")
        assert first.success, f"the flag-answered run failed.\nstdout: {first.stdout}\nstderr: {first.stderr}"

        after_first, pc1_marked, pc2_marked = await asyncio.gather(
            pc2_installed(), decision_file_exists(pc1_executor, "apt"), decision_file_exists(pc2_executor, "apt")
        )
        assert install_candidate in after_first, (
            f"{install_candidate} did not reach pc2 under --apply-package-installs, so the flag answered nothing on "
            f"a machine with no terminal.\nstdout: {first.stdout}\nstderr: {first.stderr}"
        )
        assert removal_candidate in after_first, (
            f"{removal_candidate} was removed from pc2 by a run carrying only --apply-package-installs: one flag "
            f"answers one direction.\nstdout: {first.stdout}\nstderr: {first.stderr}"
        )
        collapsed = f"{collapse_run_output(first.stdout + first.stderr)} "
        assert f"{UNASKED_ITEM_MARKER}{removal_candidate} " in collapsed, (
            f"{removal_candidate} was neither applied nor named as declined, so the group the flag does not answer "
            f"did not take the ordinary no-terminal path.\nstdout: {first.stdout}\nstderr: {first.stderr}"
        )
        assert not pc1_marked and not pc2_marked, (
            f"a flag-answered run left a decision file behind (pc1: {pc1_marked}, pc2: {pc2_marked}); no flag may "
            f"record an item as specific to a machine"
        )
        outcomes = job_outcome_statuses(first.stdout + first.stderr)
        apt_outcome = outcomes.get(job_display_name("apt_sync"))
        assert apt_outcome == "success", (
            f"apt_sync is {apt_outcome!r} in the outcome block, not success: a no-terminal run whose "
            f"review the command line answered converged something, so skipped would misreport it. {outcomes}\n"
            f"stdout: {first.stdout}\nstderr: {first.stderr}"
        )

        second = await sync_with(
            "--allow-first-sync --allow-out-of-order --apply-package-installs --apply-package-removals"
        )
        assert second.success, f"the run carrying both flags failed.\nstdout: {second.stdout}\nstderr: {second.stderr}"
        after_second = await pc2_installed()
        assert removal_candidate not in after_second, (
            f"{removal_candidate} is still on pc2 after a run carrying --apply-package-removals, so the second "
            f"direction went unanswered.\nstdout: {second.stdout}\nstderr: {second.stderr}"
        )
        assert not await decision_file_exists(pc2_executor, "apt"), (
            "the run carrying both flags left a decision file on pc2"
        )


class TestTheUnreproducibleJobsConvergeFromRecordedSnippets:
    """The three jobs that carve up "software no package manager can reproduce", each
    replaying its own recorded snippet onto the target in one run.

    `manual_deb_sync`, `manual_snap_sync` and `manual_flatpak_sync` share a base class, a
    snippet registry and a review shape, and differ only in what they detect: a package
    `apt-cache policy` names no candidate for, a snap at an `x`-prefixed revision, and a ref
    whose origin names no configured remote. Each needs a real package manager to be
    detected at all, and each had no VM run: the fourth sibling,
    `manual_installs_sync`, is the only one the suite ever exercised.

    One sync carries all three. They contend on nothing — three managers, three item ids,
    three snippets — and a run per job would cost three times the wall clock to assert the
    same thing three times.

    Each snippet's body is built by the same helper that seeds the source, so the bytes the
    target ends up with cannot drift from the bytes the source holds.

    The flatpak half strands pc1's Flathub remote, which is why this scenario can never ride
    on `test_end_to_end_sync`'s run: every flatpak claim there — remote derivation, key
    replication, filter replication — needs that remote configured. Its restore is therefore
    NOT the zero-cost cleanup this module's convention asks for but a mandatory one, since
    test order is randomised and the next flatpak test would otherwise find a stranded
    machine.
    """

    async def test_each_unreproducible_manager_replays_its_own_snippet_on_the_target(  # noqa: PLR0915 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """G189, G122, G142, F157 — a hand-installed `.deb`, a sideloaded snap and
        a ref no remote can reproduce, each with a snippet on pc1, all converging on pc2 in
        one run; and `flatpak_sync` planning nothing over the stranded ref rather than trying
        to provision a remote out of a dangling origin.

        The snap's base is read off pc2, not pc1: a base the target lacks would turn the
        replay into a multi-hundred-megabyte download inside the run. pc1 is then checked to
        hold that same base, since it is pc1 that runs `snap try` against it — the two
        machines pick from one preference list and would only diverge if their fixtures had.

        `snap_sync` is deliberately NOT enabled. It would diff the fixture snaps and add a
        second manager's work to a run whose subject is the unreproducible three, and the
        claim that it withholds a sideload from its own manifests is already settled by
        `TestARunWithNobodyToAsk`.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        sideload_dir = f"/var/tmp/pcswitcher-it-unreproducible-{uuid4().hex[:12]}"
        deb_name = ""
        sideload_name = f"pcswitcher-it-sideload-{uuid4().hex[:12]}"
        stranded = False
        # Read before the `try`: both are reads, and the cleanup below needs the remote's
        # name and scope whatever happens after this point.
        application, _version, scope, remote_name, _url, ref = await flatpak_subject(pc1_executor)
        base, source_base = await asyncio.gather(installed_base_snap(pc2_executor), installed_base_snap(pc1_executor))
        assert base == source_base, (
            f"pc2's preferred base snap is {base!r} and pc1's is {source_base!r}; the sideload is built on pc1 and "
            f"replayed on pc2, so a base only one of them holds fails one end or downloads a base on the other"
        )

        try:

            async def seed_the_deb() -> None:
                nonlocal deb_name
                deb_name = await install_a_hand_downloaded_deb(pc1_executor)
                await author_snippet(
                    pc1_executor, no_candidate_item_id(deb_name), deb_name, hand_deb_install_snippet_body(deb_name)
                )

            async def seed_the_sideload() -> None:
                await create_sideloaded_snap(pc1_executor, sideload_dir, sideload_name, base)
                await author_snippet(
                    pc1_executor,
                    snap_sideload_item_id(sideload_name),
                    sideload_name,
                    sideload_snippet_body(sideload_dir, sideload_name, base),
                )

            async def seed_the_flatpak() -> None:
                nonlocal stranded
                await strand_the_source_flatpak_remote(pc1_executor, remote_name, scope)
                stranded = True
                await author_snippet(
                    pc1_executor,
                    flatpak_no_remote_item_id(scope, ref),
                    ref,
                    flatpak_install_snippet_body(remote_name, ref, scope),
                )

            # Sequential, all on pc1: three managers on one machine, and `author_snippet`
            # rewrites the one shared registry file each time.
            await seed_the_deb()
            await seed_the_sideload()
            await seed_the_flatpak()

            deb_item = no_candidate_item_id(deb_name)
            snap_item = snap_sideload_item_id(sideload_name)
            flatpak_item = flatpak_no_remote_item_id(scope, ref)

            # `flatpak_sync` before `manual_flatpak_sync`: the withholding claim is about
            # what the ordinary flatpak job does when it meets a ref it cannot reproduce, so
            # it has to run, and it has to run first.
            await write_package_sync_config(
                pc1_executor,
                manual_deb_sync=True,
                manual_snap_sync=True,
                flatpak_sync=True,
                manual_flatpak_sync=True,
            )
            decisions = dict.fromkeys((deb_item, snap_item, flatpak_item), Decision.APPLY)
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=600.0,
                login_shell=True,
            )
            assert sync_result.success, (
                f"the run replaying three snippets failed.\nstdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            installed, snaps, apps, registry = await asyncio.gather(
                pc2_executor.run_command(
                    "dpkg-query --show --showformat='${Package}\\t${Status}\\n'", login_shell=False, timeout=20.0
                ),
                pc2_executor.run_command("snap list --all", login_shell=False, timeout=20.0),
                flatpak_app_rows(pc2_executor),
                SnippetRegistry(pc2_executor).load(),
            )

            assert deb_name in parse_dpkg_installed(installed.stdout), (
                f"{deb_name} is not installed on pc2, so `manual_deb_sync` replayed no snippet for a package no "
                f"repository supplies.\nstdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            revisions = parse_snap_list_names_revisions(snaps.stdout)
            assert sideload_name in revisions, (
                f"{sideload_name} is not on pc2, so `manual_snap_sync` replayed no snippet for a sideloaded snap.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            assert revisions[sideload_name].startswith("x"), (
                f"pc2 holds {sideload_name} at revision {revisions[sideload_name]!r}, which is not a sideload: the "
                f"replay installed it from the store instead of from local bytes"
            )
            assert application in [row[0] for row in apps], (
                f"{application} is not installed on pc2, so `manual_flatpak_sync` replayed no snippet for a ref no "
                f"remote can reproduce.\nstdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            for item in (deb_item, snap_item, flatpak_item):
                assert item in registry, (
                    f"pc2's snippet registry does not hold {item} after the run, so the replay read a registry the "
                    f"push never delivered. pc2 holds: {sorted(registry)}"
                )

            # `flatpak_sync`'s own half: pc1's only app and its runtime both name a remote
            # pc1 no longer configures. Before the withholding rule those origins became
            # remotes the run tried to add, from a pseudo-origin carrying no URL at all.
            remotes = await pc2_executor.run_command(
                f"flatpak remotes {'--user' if scope == 'user' else '--system'} --columns=name,url",
                login_shell=False,
                timeout=20.0,
            )
            urls = {
                fields[0]: (fields[1] if len(fields) > 1 else "")
                for fields in (line.split("\t") for line in nonblank_lines(remotes.stdout))
            }
            assert urls, f"pc2 reports no flatpak remotes at all:\n{remotes.stdout}"
            assert all(url for url in urls.values()), (
                f"pc2 carries a flatpak remote with no URL: {urls}. A ref whose origin names no configured remote "
                f"must be withheld, never turned into a remote to provision"
            )
            assert remote_name in urls, (
                f"pc2 no longer configures {remote_name}, though its own runtime still installs from it: {urls}"
            )
            assert FIXTURE_UNUSED_FLATPAK_REMOTE not in urls, (
                f"{FIXTURE_UNUSED_FLATPAK_REMOTE} reached pc2, though no approved ref comes from it: {urls}"
            )
        finally:

            async def clean_the_source() -> None:
                await remove_sideloaded_snap(pc1_executor, sideload_dir, sideload_name)
                if deb_name:
                    await pc1_executor.run_command(
                        f"sudo dpkg --purge {shlex.quote(deb_name)}", login_shell=False, timeout=60.0
                    )
                if stranded:
                    # Mandatory, not zero-cost: every other flatpak claim in this module
                    # needs pc1's remote configured, and test order is randomised.
                    await restore_flatpak_source_baseline(pc1_executor, remote_name, scope, "")

            async def clean_the_target() -> None:
                await remove_sideloaded_snap(pc2_executor, sideload_dir, sideload_name)
                if deb_name:
                    await pc2_executor.run_command(
                        f"sudo dpkg --purge {shlex.quote(deb_name)}", login_shell=False, timeout=60.0
                    )
                await restore_flatpak_target_baseline(pc2_executor)

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestWhereAConflictingItemsPermanentMarkLands:
    """`PKG-FR-MARK-SIDE`'s unattended fallback, over the product's only conflicting item
    class.

    It keeps a sync of its own because what it needs is a run that CONVERGES NOTHING and
    still writes state: an item answered "never again" is refused this run and every later
    one, so no converging run can carry it.
    """

    async def test_an_unattended_permanent_answer_on_a_conflicting_item_lands_on_the_target(
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """H256 — a run with no person answers a conflicting item permanently; the mark lands
        on the target's decision file alone, and neither machine's copy of the file moves.

        `PKG-FR-MARK-SIDE` asks which machine a conflicting item's permanent mark is about,
        and asks it on a `prompt_toolkit` screen reached only after the interactive per-group
        loop. Both routes that exist without a person return before it — the automation
        variable answers `Decision`s and knows nothing about sides, and a run with no
        terminal never enters the loop — so `both` and the source side cannot be produced on
        a VM at all, and are proven at the unit tier and in the manual playbook.

        What every scripted and CI run actually gets is the fallback, and it had no VM proof:
        a `CHANGE` answered permanently with no side named is the TARGET's mark. So is the
        conflicting item class itself — an `/etc/apt/apt.conf.d` divergence is the only item
        the product treats this way, and no run had ever built one.

        Nothing converges: a permanent answer is a refusal that outlives the run, so both
        machines must still hold their own bytes afterwards.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        filename, source_body, target_body = await create_conflicting_apt_conf_file(pc1_executor, pc2_executor)
        try:
            await write_apt_sync_config(pc1_executor)
            item_id = apt_config_item_id(filename)
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi({item_id: Decision.SKIP_ALWAYS})}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=300.0,
                login_shell=True,
            )
            assert sync_result.success, (
                f"the run recording a permanent answer failed.\nstdout: {sync_result.stdout}\n"
                f"stderr: {sync_result.stderr}"
            )

            source_entries, target_entries, source_now, target_now = await asyncio.gather(
                DecisionFile("apt", pc1_executor).load(),
                DecisionFile("apt", pc2_executor).load(),
                read_apt_conf_file(pc1_executor, filename),
                read_apt_conf_file(pc2_executor, filename),
            )
            assert item_id in target_entries, (
                f"{item_id} is in no entry of pc2's apt decision file, so the permanent answer landed on neither "
                f"machine or on the wrong one. pc2 holds: {sorted(target_entries)}\nstdout: {sync_result.stdout}"
            )
            assert item_id not in source_entries, (
                f"{item_id} was also recorded on pc1, which nobody named: with no side answered the mark is the "
                f"target's alone. pc1 holds: {sorted(source_entries)}"
            )
            assert source_now == source_body, (
                f"pc1's own {filename} changed during a run that answered it permanently: {source_now!r}"
            )
            assert target_now == target_body, (
                f"pc2's {filename} was overwritten by an item answered 'never again': {target_now!r}. A permanent "
                f"answer refuses the write, it does not perform it once first"
            )
        finally:
            await cleanup_in_parallel(
                remove_apt_conf_file(pc1_executor, filename), remove_apt_conf_file(pc2_executor, filename)
            )


class TestAStrayAptHoldEndsTheRun:
    """`PKG-FR-HOLD-WITHOUT-PACKAGE` against real `apt-mark` state: a hold naming a package
    its machine does not have ends the run before anything is written.

    It keeps a sync of its own for the reason the ESM gate does -- the run it needs is one
    that ABORTS, and no converging run can be that.
    """

    async def test_a_hold_naming_a_package_the_machine_does_not_have_ends_the_run(  # noqa: PLR0913, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """B16 — pc2 records a hold for a package it does not have; the run ends naming the
        package and pc2, and pc2's package state is byte-identical afterwards.

        The run is given real work first -- a package removed from pc2 that it would
        otherwise install -- so "nothing was written" is a claim about a run that had
        something to write. `MachinePackageState` is the comparison, because the article's
        "before anything is written" reaches further than the one package.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        ghost = await a_name_apt_knows_the_machine_does_not_have(pc2_executor)
        install_candidate = apt_subjects.install_direction[0]
        try:
            # One chain per machine, run at once: pc2's hold follows its own removal because
            # both are apt writes on that machine, and neither waits on pc1's install.
            async def seed_the_target() -> CommandResult:
                await ensure_absent(pc2_executor, install_candidate)
                return await pc2_executor.run_command(
                    f"sudo apt-mark hold {shlex.quote(ghost)}", login_shell=False, timeout=30.0
                )

            _, held = await asyncio.gather(
                ensure_installed_and_manual(pc1_executor, install_candidate), seed_the_target()
            )
            assert held.success, f"Failed to hold {ghost} on pc2: {held.stderr}"
            recorded = await pc2_executor.run_command("apt-mark showhold", login_shell=False, timeout=15.0)
            assert ghost in nonblank_lines(recorded.stdout), (
                f"pc2 did not record a hold for {ghost}, so the bookkeeping failure this test is about does not "
                f"exist on it.\n{recorded.stdout}"
            )

            await write_apt_sync_config(pc1_executor)
            before = await capture_machine_package_state(pc2_executor)

            item_id = AptPackageItem(name=install_candidate, version="").item_id
            sync_cmd = (
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment(item_id)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync"
            )
            sync_result = await pc1_executor.run_command(sync_cmd, timeout=300.0, login_shell=True)
            assert not sync_result.success, (
                "a hold naming a package the machine does not have must end the run.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            collapsed = collapse_run_output(sync_result.stdout + sync_result.stderr)
            assert "apt holds naming packages the machine does not have installed:" in collapsed, (
                f"the run did not end over the stray hold on {ghost}.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )
            assert f"pc2: {ghost} — clear with `sudo apt-mark unhold {ghost}`" in collapsed, (
                f"the run did not name {ghost}, the machine holding it and the command that clears it.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            after = await capture_machine_package_state(pc2_executor)
            assert after == before, (
                "the run wrote to pc2 before ending over a hold it could not act on.\n"
                f"before: {before}\nafter: {after}"
            )
        finally:
            await pc2_executor.run_command(
                f"sudo apt-mark unhold {shlex.quote(ghost)}", login_shell=False, timeout=30.0
            )


class TestTheSyncWindowHoldIsTimed:
    """Both self-healing suspensions a sync window engages, over one killed run and the run
    that comes after it.

    `PKG-FR-SNAP-REFRESH-PAUSE`: the value snapd is left holding is a timed instant on each
    machine's own clock, so a run that dies without cleaning up leaves a hold that lapses
    rather than one that never does.

    `PKG-FR-APT-TIMER-PAUSE`: the same shape with a different mechanism, because
    `systemctl stop` carries no expiry of its own. A run stops both apt timers and hands
    each machine a TRANSIENT systemd timer that starts them again 6h later; a run that dies
    leaves that promise loaded, and the NEXT run settles it instead of letting it fire
    part-way through a later sync.

    Only a real run can show either, and only a run that never finishes: both values exist
    solely inside the sync window, and both are put back by the cleanup a SIGKILL denies.
    No completed run can carry these claims, which is why they keep a sync of their own —
    and why they share it, since it is the same killed run.

    The apt timers need arming first. The VM baseline masks them and their services so a
    background apt cannot take the dpkg lock from another test; the orchestrator only
    touches timers it finds loaded and active, so on an unmodified VM this whole feature is
    inert. `arm_apt_timers` unmasks all four and neuters each service's `ExecStart` to
    `/bin/true` instead, which is what keeps an armed timer from running actual apt — the
    mask cannot serve as that guard, because systemd refuses to start a timer whose
    triggered unit is masked. `restore_apt_timer_mask` puts every mask back in the `finally`.
    """

    async def test_a_killed_run_leaves_a_timed_hold_on_each_machines_own_clock(  # noqa: PLR0915 - one killed run, two suspensions to read off both machines
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """E88, E89, K94, K103, K121, K123 — A sync is killed inside its own window; what
        snapd is left holding on BOTH machines is an instant in that machine's own near
        future, never `forever`, and both machines' apt timers are left stopped with a
        transient unit due to start them again inside 6h. A second run then settles that
        promise: it finds the timers active again and the transient unit gone.

        `apt_sync` is enabled LAST in the config so that job order — which is config order —
        puts it after the `dummy_success` the kill lands inside. It therefore never
        executes, and does not need to: the suspension is gated on the config key alone and
        happens before the first job runs. What it costs is two `systemctl` calls and one
        `systemd-run` per machine.

        The second run is inside this test body rather than beside it because the dead run's
        leftovers ARE its precondition — the module's "state is converged to, not restored"
        convention taken literally. It is non-interactive with no automation env, so
        `apt_sync` reads both machines and raises `JobSkipped` without converging anything;
        the timers coming back is therefore attributable to the settle path alone, since
        this run's own capture found them already stopped and so stopped nothing itself.

        Killed with SIGKILL so no cleanup path can run: an orchestrator that restored the
        prior value would leave nothing to read, and a run that exited normally would say
        nothing about the case the article is about.

        `dummy_success` is enabled after `snap_sync` purely to widen the window: it sleeps
        for its configured default on each machine, which is what gives the poll below
        something to catch the run in the middle of. Both machines' `refresh.hold` is
        cleared first, so "a hold is set at all" is an unambiguous signal that the run wrote
        one, and both are put back exactly as found in the `finally`.

        The comparison is against each machine's OWN clock, never this runner's: an expiry
        computed anywhere else would still look like a future instant here, and would lapse
        at the wrong moment on the machine that has to honour it.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        pc1_prior_hold, pc2_prior_hold = await asyncio.gather(
            capture_system_refresh_hold(pc1_executor), capture_system_refresh_hold(pc2_executor)
        )
        run_log = f"/var/tmp/pcswitcher-it-killed-sync-{uuid4().hex[:12]}.log"
        pc1_timers: AptTimerBaseline | None = None
        pc2_timers: AptTimerBaseline | None = None

        try:
            pc1_timers, pc2_timers = await asyncio.gather(arm_apt_timers(pc1_executor), arm_apt_timers(pc2_executor))
            _ = await asyncio.gather(
                restore_system_refresh_hold(pc1_executor, None), restore_system_refresh_hold(pc2_executor, None)
            )
            cleared_source, cleared_target = await asyncio.gather(
                capture_system_refresh_hold(pc1_executor), capture_system_refresh_hold(pc2_executor)
            )
            assert cleared_source is None, "pc1 still holds a refresh.hold"
            assert cleared_target is None, "pc2 still holds a refresh.hold"

            # `apt_sync` last: the kill lands inside `dummy_success`, so the job never runs
            # while its suspension — taken before the first job — still happens.
            await write_package_sync_config(pc1_executor, snap_sync=True, dummy_success=True, apt_sync=True)

            started = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} setsid nohup"
                f" pc-switcher sync pc2 --yes --allow-first-sync > {run_log} 2>&1 < /dev/null &",
                timeout=60.0,
                login_shell=True,
            )
            assert started.success, f"could not start a sync in the background: {started.stderr}"

            engaged_source: str | None = None
            engaged_target: str | None = None
            stopped_source: dict[str, tuple[str, str]] = {}
            stopped_target: dict[str, tuple[str, str]] = {}

            def all_stopped(states: dict[str, tuple[str, str]]) -> bool:
                """Both apt timers loaded and no longer running on one machine."""
                return len(states) == len(APT_TIMERS) and all(active != "active" for _load, active in states.values())

            deadline = asyncio.get_running_loop().time() + HOLD_POLL_TIMEOUT_SECONDS
            while asyncio.get_running_loop().time() < deadline:
                # The only commands this module issues while a sync is running: `snap get`
                # and `systemctl show`, which read and write nothing, so neither can disturb
                # the run they are watching.
                engaged_source, engaged_target, stopped_source, stopped_target = await asyncio.gather(
                    capture_system_refresh_hold(pc1_executor),
                    capture_system_refresh_hold(pc2_executor),
                    apt_timer_states(pc1_executor),
                    apt_timer_states(pc2_executor),
                )
                if engaged_source and engaged_target and all_stopped(stopped_source) and all_stopped(stopped_target):
                    break
                await asyncio.sleep(HOLD_POLL_INTERVAL_SECONDS)
            log = await pc1_executor.run_command(f"cat {run_log}", login_shell=False, timeout=30.0)
            assert engaged_source and engaged_target, (
                "the run never paused snapd auto-refresh on both machines, so there is no window to die inside "
                f"(pc1: {engaged_source!r}, pc2: {engaged_target!r}).\n{log.stdout}"
            )
            assert all_stopped(stopped_source) and all_stopped(stopped_target), (
                "the run never stopped both machines' apt timers inside its own window "
                f"(pc1: {stopped_source}, pc2: {stopped_target}).\n{log.stdout}"
            )

            killed = await pc1_executor.run_command(KILL_RUNNING_SYNC_CMD, login_shell=False, timeout=30.0)
            assert killed.success, (
                f"no running sync to kill — the run had already finished and restored both machines.\n{log.stdout}"
            )

            for executor, machine in ((pc1_executor, "pc1"), (pc2_executor, "pc2")):
                left = await capture_system_refresh_hold(executor)
                assert left is not None, (
                    f"{machine} was left with no refresh.hold at all by a run that died inside its own window"
                )
                assert left != "forever", (
                    f"{machine} was left with an INDEFINITE snapd refresh.hold by a run that died: nothing will ever "
                    "lift it, so that machine stops refreshing its snaps for good"
                )
                lapses = parse_rfc3339_utc(left)
                now = await machine_utc_now(executor)
                assert lapses > now, (
                    f"{machine}'s refresh.hold {left!r} is not in its own future (its clock reads {now}), so the "
                    "suspension either never took effect or was computed against another machine's clock"
                )
                assert lapses - now <= SNAP_HOLD_EXPECTED_DURATION, (
                    f"{machine}'s refresh.hold {left!r} lapses {lapses - now} from now, further ahead than the "
                    f"{SNAP_HOLD_EXPECTED_DURATION} a sync window asks for"
                )
                assert lapses - now >= SNAP_HOLD_EXPECTED_DURATION - SNAP_HOLD_DURATION_SLACK, (
                    f"{machine}'s refresh.hold {left!r} lapses {lapses - now} from now, far sooner than the "
                    f"{SNAP_HOLD_EXPECTED_DURATION} a sync window asks for"
                )

            # The apt half of the same death. `systemctl stop` cannot lapse by itself, so
            # what must outlive the run is the transient unit scheduled BEFORE the stop.
            for executor, machine in ((pc1_executor, "pc1"), (pc2_executor, "pc2")):
                left_stopped = await apt_timer_states(executor)
                assert all_stopped(left_stopped), (
                    f"{machine}'s apt timers are not stopped after the run died inside its own window: {left_stopped}"
                )
                fires_at = await pending_apt_timer_restore(executor)
                assert fires_at is not None, (
                    f"{machine} was left with its apt timers stopped and NO pending restore, so its automatic "
                    f"updates stay off until someone notices"
                )
                now = await machine_utc_now(executor)
                assert fires_at > now, (
                    f"{machine}'s pending apt-timer restore is due at {fires_at}, not in its own future (its clock "
                    f"reads {now}) — the deadline was computed against another machine's clock"
                )
                assert fires_at - now <= APT_TIMER_EXPECTED_DURATION, (
                    f"{machine}'s apt timers come back in {fires_at - now}, further ahead than the "
                    f"{APT_TIMER_EXPECTED_DURATION} a sync window asks for"
                )
                assert fires_at - now >= APT_TIMER_EXPECTED_DURATION - APT_TIMER_DURATION_SLACK, (
                    f"{machine}'s apt timers come back in {fires_at - now}, far sooner than the "
                    f"{APT_TIMER_EXPECTED_DURATION} a sync window asks for"
                )

            # A later run adopts the dead run's promise and settles it. Nothing here answers
            # a review, so `apt_sync` reads both machines and skips; the timers can only
            # come back through the settle path, because this run's own capture found them
            # already stopped and therefore stopped — and scheduled — nothing.
            settled = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} pc-switcher sync pc2 --yes --allow-first-sync --allow-out-of-order",
                timeout=300.0,
                login_shell=True,
            )
            assert settled.success, (
                f"the run after the killed one failed.\nstdout: {settled.stdout}\nstderr: {settled.stderr}"
            )
            for executor, machine in ((pc1_executor, "pc1"), (pc2_executor, "pc2")):
                back = await apt_timer_states(executor)
                running = {unit: active for unit, (_load, active) in back.items() if active == "active"}
                assert len(running) == len(APT_TIMERS), (
                    f"{machine}'s apt timers are still not running after a later sync: {back}. A dead run's promise "
                    f"is settled by the next run, not left for its 6h deadline to fire mid-sync"
                )
                assert await pending_apt_timer_restore(executor) is None, (
                    f"{machine} still carries a pending {APT_TIMER_RESTORE_UNIT} after the run that settled it; the "
                    f"transient unit must be released once its work is done"
                )
        finally:
            # The kill comes first and alone: a sync still running would write both machines'
            # `refresh.hold` again after the restores below.
            await pc1_executor.run_command(KILL_RUNNING_SYNC_CMD, login_shell=False, timeout=30.0)

            async def clean_the_source() -> None:
                await restore_system_refresh_hold(pc1_executor, pc1_prior_hold)
                await pc1_executor.run_command(f"rm --force {run_log}", login_shell=False, timeout=15.0)
                # Cancel before re-masking: a transient unit this test's run left behind
                # would otherwise start the timers again later in the session, under a mask
                # that says they are off.
                await cancel_pending_apt_timer_restore(pc1_executor)
                if pc1_timers is not None:
                    await restore_apt_timer_mask(pc1_executor, pc1_timers)

            async def clean_the_target() -> None:
                await restore_system_refresh_hold(pc2_executor, pc2_prior_hold)
                await cancel_pending_apt_timer_restore(pc2_executor)
                if pc2_timers is not None:
                    await restore_apt_timer_mask(pc2_executor, pc2_timers)

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestSnapHoldCaptureTiming:
    """The VM check #208 D9 promised and never got (L10), in the half that needs no sync.

    `SnapSyncJob` reads per-snap holds out of `snap list`'s Notes column DURING the sync,
    i.e. inside the window in which the orchestrator has a system-wide `refresh.hold`
    engaged on both hosts. D9 assumes those are separate snapstate -- that a system-wide
    hold neither sets nor clears an individual snap's `held` note -- and says so in a
    comment in `packages/snap_listing.parse_snap_list`. Nothing had ever checked it against a real
    snapd.

    The end-to-end half of the same assumption, where a hold set on the source reaches the
    target through a real sync window, is one of the divergences the converging sync in
    `tests/integration/test_end_to_end_sync.py` seeds.
    """

    async def test_system_refresh_hold_does_not_mask_a_per_snap_held_note(
        self,
        pc2_executor: BashLoginRemoteExecutor,
    ) -> None:
        """E71 — With a system-wide `refresh.hold` engaged, a per-snap hold still reads `held`
        in `snap list` Notes, and a snap WITHOUT a per-snap hold still reads no `held`.

        Both directions matter. If the system hold masked the note, capture inside the
        sync window would silently drop every hold the user set (holds would never
        replicate). If it ADDED the note, capture would invent a hold for every snap on
        the machine. D9's fail-safe (a system hold flips both hosts symmetrically, so a
        spurious flag cancels out in the membership diff) covers the second case only as
        long as both hosts are held -- which is why this asserts the note itself rather
        than relying on the diff to absorb it.

        Runs no sync, so it needs neither a pc-switcher install nor the state reset: the
        subject is snapd's own semantics, read straight off `snap list`.
        """
        held_name, unheld_name = await holdable_snaps(pc2_executor, count=2)

        prior_hold = await capture_system_refresh_hold(pc2_executor)
        try:
            hold_result = await pc2_executor.run_command(
                f"sudo snap refresh --hold=forever {shlex.quote(held_name)}", login_shell=False, timeout=60.0
            )
            assert hold_result.success, f"Failed to set a per-snap hold on {held_name}: {hold_result.stderr}"

            # Baseline, before any system-wide hold exists: the per-snap hold is visible
            # at all. Without this the assertion below could pass vacuously on a snapd
            # that never writes `held` into Notes.
            assert "held" in await snap_notes(pc2_executor, held_name), (
                f"snapd did not report `held` in `snap list` Notes for {held_name} after "
                "`snap refresh --hold=forever` -- the per-snap hold mechanism this assumption is about is not visible"
            )

            await engage_system_refresh_hold(pc2_executor)
            engaged = await capture_system_refresh_hold(pc2_executor)
            assert engaged is not None, (
                "system-wide refresh.hold did not take effect; the check below would be vacuous"
            )

            notes_under_system_hold = await snap_notes(pc2_executor, held_name)
            assert "held" in notes_under_system_hold, (
                f"#208 D9 IS FALSE: with a system-wide refresh.hold engaged ({engaged}), {held_name}'s per-snap hold "
                f"no longer reads `held` in `snap list` Notes (notes: {sorted(notes_under_system_hold)}). "
                "snap_sync captures inside exactly this window, so every per-snap hold would be silently dropped -- "
                "the capture must move BEFORE the sync-window hold is applied."
            )

            unheld_notes = await snap_notes(pc2_executor, unheld_name)
            assert "held" not in unheld_notes, (
                f"#208 D9 IS FALSE in the other direction: a system-wide refresh.hold ({engaged}) put `held` "
                f"into {unheld_name}'s Notes even though no per-snap hold was set on it "
                f"(notes: {sorted(unheld_notes)}) -- capture inside the sync window would invent holds."
            )
        finally:
            await pc2_executor.run_command(
                f"sudo snap refresh --unhold {shlex.quote(held_name)}", login_shell=False, timeout=60.0
            )
            await restore_system_refresh_hold(pc2_executor, prior_hold)


class TestTheStockSkeletonTheScanRefusesToName:
    """The tripwire under the hardcoded `/usr/local` skeleton `manual_installs_sync` refuses
    to present. It needs no sync at all -- the subject is one file the distribution ships.
    """

    async def test_the_stock_skeleton_is_still_what_base_files_creates(
        self, pc1_executor: BashLoginRemoteExecutor
    ) -> None:
        """G114 — the machine's own `base-files.postinst` must still create exactly the nine
        entries directly under `/usr/local` that the scan refuses to present.

        The list is hardcoded in the job for predictability — what the scan presents must not
        change with whatever a postinst says on the day — so this is the assertion that
        catches a distribution changing it: a failure here means the skeleton moved and the
        constant has to follow, not that a run is broken.

        `/usr/local` itself and `share/man` are excluded on purpose: the first is a scan root
        rather than an entry of anything, and the second is not directly under `/usr/local`,
        which is the only level the scan can meet these at.
        """
        postinst = await pc1_executor.run_command(
            "cat /var/lib/dpkg/info/base-files.postinst", login_shell=False, timeout=15.0
        )
        assert postinst.success, f"could not read base-files.postinst: {postinst.stderr}"

        created = set(re.findall(r"^\s*install_local_dir\s+(/usr/local/[^\s/]+)\s*$", postinst.stdout, re.MULTILINE))
        symlinked = set(re.findall(r'ln -s\S*\s+\S+\s+"?\$DPKG_ROOT(/usr/local/[^\s/"]+)"?', postinst.stdout))

        assert created | symlinked == {stock for stock in STOCK_DIRECTORIES if stock.count("/") == 3}, (
            "base-files no longer creates the `/usr/local` skeleton the scan is built on; "
            f"it declares {sorted(created | symlinked)}.\n{postinst.stdout}"
        )


class TestOneManagerAtATime:
    """Four divergences standing side by side, converged one job at a time, and then the run
    that has nothing left to do.

    Nothing else can carry these five runs. Each of the first four enables exactly ONE package
    job, which is the premise of the claim it settles: a run with a second job enabled cannot
    say that the second manager's divergence survived because that job was never asked to
    converge it. And the fifth is a fixed point that only exists once the other four have run
    -- the pair reaches "everything approved has converged" by this scenario's own history, so
    the run that observes it cannot be borrowed from anywhere.

    The seeding is deliberately leaner than
    `package_sync_scenario.seed_a_divergence_in_every_manager`: that one also builds a vendor
    repository, an always-sync pin, a ref filter and a target-only remote, each of which is a
    fifth thing for some run to converge and a sixth to clean up, and none of which any claim
    here is about. What is seeded is exactly the four divergences the four jobs answer.

    Both machines' snapd auto-refresh is paused throughout (the same timed `refresh.hold` a
    sync engages), because the snap divergence is asserted to SURVIVE three runs and to be
    identical across a fourth; a background refresh moving a revision would read as a job
    doing something.
    """

    async def test_each_job_alone_converges_its_own_manager_and_the_fifth_run_moves_nothing(  # noqa: PLR0913, PLR0915, PLR0917 - pytest fixtures, injected by name
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        apt_subjects: AptSubjects,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """K9, K10, K11, K12, G67, N8, J2, F21 — one divergence per manager, five pc1 -> pc2 runs.

        Runs 1 to 4 enable `apt_sync`, `snap_sync`, `flatpak_sync` and
        `manual_installs_sync` respectively, and each approves its own manager's only item.
        Every one of them settles TWO halves, both read off pc2's own package managers and
        filesystem: the enabled job converged its manager, and the three disabled jobs left
        their divergences exactly where they were. The second half is the whole point, so it
        is asserted as pc2's state rather than as a log line that failed to appear.

        No run enables `folder_sync` (G67): the registry reaching pc2 in run 4 is
        `manual_installs_sync`'s own `send_file`, and a mirror of the directory it lives in
        would be a second route to the same file.

        Run 5 enables all four over the pair the first four converged, and answers nothing.
        pc2's whole `MachinePackageState` -- both installed sets, `/etc/apt`'s digests, the
        snap revisions, the refs and the remote table -- is byte-identical across it, every
        manager reports that it has no change to apply, and no review line names any of the
        four subjects.

        That last assertion is scoped to the four subjects on purpose. The other scenarios in
        this module leave packages, snaps and refs diverged between the two machines by
        design (this module's own docstring: what one scenario leaves behind is the next
        one's precondition), and an item that is still genuinely diverged is legitimately
        presented again -- which is not what a fixed point promises about the items THIS
        scenario converged.

        The snippet authored for the unowned path creates that same path on pc2, so run 4
        converges the manual-install divergence rather than merely replaying against it: a
        finding the target already holds is subtracted before it becomes a diff
        (`PKG-FR-MANUAL-DIFF`), which is what makes run 5 a fixed point for this manager too.

        `--allow-out-of-order` bypasses the unrelated W3 consecutive-push gate every run
        after the first would otherwise trip (ADR-015).
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        uniq = uuid4().hex[:12]
        apt_candidate = apt_subjects.install_direction[0]
        apt_item_id = AptPackageItem(name=apt_candidate, version="").item_id
        unowned_path = f"/opt/pcswitcher-it-one-at-a-time-{uniq}"
        manual_item_id = unowned_item_id(unowned_path)
        # Mirrors `create_unowned_marker`: a directory holding a file is what the scan calls a
        # finding, so pc2 ends run 4 holding the same one and run 5 has nothing to present.
        snippet_body = (
            f"sudo mkdir --parents {shlex.quote(unowned_path)} && sudo touch {shlex.quote(f'{unowned_path}/marker')}"
        )

        application, version, scope, remote_name, _url, ref = await flatpak_subject(pc1_executor)
        ref_item_id = FlatpakItem(
            application=application, version=version, origin=remote_name, scope=scope, ref=ref
        ).item_id
        scope_flag = "--user" if scope == "user" else "--system"
        sudo = "sudo " if scope == "system" else ""

        snap_name = (await snap_subjects(pc1_executor, pc2_executor, count=1))[0]
        pc1_prior_hold, pc2_prior_hold = await asyncio.gather(
            capture_system_refresh_hold(pc1_executor), capture_system_refresh_hold(pc2_executor)
        )

        async def what_pc2_has() -> tuple[bool, str | None, bool, bool]:
            """pc2's four managers, one read each and all four at once: whether the apt
            subject is installed, which revision the snap is on, whether the fixture app is
            installed, and whether the unowned path exists.
            """
            installed, revision, apps, unowned = await asyncio.gather(
                pc2_executor.run_command(
                    "dpkg-query --show --showformat='${Package}\\t${Status}\\n'", login_shell=False, timeout=20.0
                ),
                snap_revision(pc2_executor, snap_name),
                flatpak_app_rows(pc2_executor),
                pc2_executor.run_command(f"sudo test -d {shlex.quote(unowned_path)}", login_shell=False, timeout=10.0),
            )
            return (
                apt_candidate in parse_dpkg_installed(installed.stdout),
                revision,
                application in [row[0] for row in apps],
                unowned.success,
            )

        async def sync_with(label: str, decisions: dict[str, Decision], *, flags: str) -> CommandResult:
            """Run one sync against the config the caller has just written for it."""
            result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)} "
                f"pc-switcher sync pc2 --yes {flags}",
                timeout=600.0,
                login_shell=True,
            )
            assert result.success, (
                f"the {label} run exited {result.exit_code}.\nstdout: {result.stdout}\nstderr: {result.stderr}"
            )
            return result

        repeat = "--allow-first-sync --allow-out-of-order"
        try:
            _ = await asyncio.gather(
                engage_system_refresh_hold(pc1_executor), engage_system_refresh_hold(pc2_executor)
            )

            source_revision = await snap_revision(pc1_executor, snap_name)
            assert source_revision, f"{snap_name} is not installed on pc1, so there is no revision to converge to"
            alternate_revision = await alternate_snap_revision(pc2_executor, snap_name, source_revision)

            # One chain per machine, run at once: the two machines' package managers and
            # filesystems contend on nothing.
            async def seed_the_source() -> None:
                await ensure_installed_and_manual(pc1_executor, apt_candidate)
                await create_unowned_marker(pc1_executor, unowned_path)
                await author_snippet(pc1_executor, manual_item_id, unowned_path, snippet_body)

            async def seed_the_target() -> None:
                await ensure_absent(pc2_executor, apt_candidate)
                diverged = await pc2_executor.run_command(
                    f"sudo snap refresh --revision={shlex.quote(alternate_revision)} {shlex.quote(snap_name)}",
                    login_shell=False,
                    timeout=180.0,
                )
                assert diverged.success, (
                    f"could not move pc2's {snap_name} to revision {alternate_revision}: {diverged.stderr}"
                )
                # Deleting the remote too is what makes run 3's remote a DERIVED write rather
                # than one pc2 already had.
                dropped = await pc2_executor.run_command(
                    f"{sudo}flatpak uninstall {scope_flag} --assumeyes {shlex.quote(application)} || true; "
                    f"{sudo}flatpak remote-delete {scope_flag} --force {shlex.quote(remote_name)} || true",
                    login_shell=False,
                    timeout=120.0,
                )
                assert dropped.success, f"could not take {application} and {remote_name} off pc2: {dropped.stderr}"

            _ = await finish_both(seed_the_source(), seed_the_target())
            assert await what_pc2_has() == (False, alternate_revision, False, False), (
                "pc2 does not hold the four divergences this scenario seeded, so no run below converges anything"
            )

            # -- run 1: apt alone --------------------------------------------------------
            await write_package_sync_config(pc1_executor, apt_sync=True)
            first = await sync_with("apt-only", {apt_item_id: Decision.APPLY}, flags="--allow-first-sync")
            assert await what_pc2_has() == (True, alternate_revision, False, False), (
                f"the apt-only run did not converge {apt_candidate} on pc2, or it moved a manager whose job was "
                f"never enabled.\nstdout: {first.stdout}\nstderr: {first.stderr}"
            )

            # -- run 2: snap alone -------------------------------------------------------
            await write_package_sync_config(pc1_executor, snap_sync=True)
            second = await sync_with("snap-only", {f"snap:{snap_name}": Decision.APPLY}, flags=repeat)
            assert await what_pc2_has() == (True, source_revision, False, False), (
                f"the snap-only run did not bring pc2's {snap_name} to revision {source_revision}, or it moved a "
                f"manager whose job was never enabled.\nstdout: {second.stdout}\nstderr: {second.stderr}"
            )

            # -- run 3: flatpak alone ----------------------------------------------------
            await write_package_sync_config(pc1_executor, flatpak_sync=True)
            third = await sync_with("flatpak-only", {ref_item_id: Decision.APPLY}, flags=repeat)
            assert await what_pc2_has() == (True, source_revision, True, False), (
                f"the flatpak-only run did not install {ref} on pc2, or it moved a manager whose job was never "
                f"enabled.\nstdout: {third.stdout}\nstderr: {third.stderr}"
            )
            after_remotes = nonblank_lines(
                (
                    await pc2_executor.run_command(
                        f"flatpak remotes {scope_flag} --columns=name", login_shell=False, timeout=15.0
                    )
                ).stdout
            )
            assert remote_name in after_remotes, (
                f"{application} is installed on pc2 but {remote_name} is not configured there, so the remote the "
                f"approved ref derives was never written.\nstdout: {third.stdout}\nstderr: {third.stderr}"
            )

            # -- run 4: manual installs alone --------------------------------------------
            await write_package_sync_config(pc1_executor, manual_installs_sync=True)
            fourth = await sync_with("manual-only", {manual_item_id: Decision.APPLY}, flags=repeat)
            assert await what_pc2_has() == (True, source_revision, True, True), (
                f"the manual-only run did not replay the snippet for {unowned_path} on pc2, or it moved a manager "
                f"whose job was never enabled.\nstdout: {fourth.stdout}\nstderr: {fourth.stderr}"
            )
            pushed = await SnippetRegistry(pc2_executor).load()
            assert manual_item_id in pushed, (
                f"pc2's registry holds {sorted(pushed)} rather than an entry for {unowned_path}: the snippet replayed "
                "from a registry that never reached the target"
            )

            # -- run 5: all four, over a pair with nothing left to converge ---------------
            await write_package_sync_config(
                pc1_executor, apt_sync=True, snap_sync=True, flatpak_sync=True, manual_installs_sync=True
            )
            before = await capture_machine_package_state(pc2_executor)
            fifth = await sync_with("fixed-point", {}, flags=repeat)
            after = await capture_machine_package_state(pc2_executor)
            assert after == before, (
                f"the run changed pc2's package state although everything it was approved to converge already had.\n"
                f"before: {before}\nafter: {after}"
            )

            collapsed = collapse_run_output(fifth.stdout + fifth.stderr)
            for noun_plural in ("apt packages", "snaps", "flatpaks", "manually installed apps"):
                assert f"No {noun_plural} to change" in collapsed, (
                    f"{noun_plural} did not report that there was nothing to apply.\n{collapsed}"
                )
            # `reviewed <label> (` is the phrase the review's own decision pass logs per item,
            # and the whole phrase is the witness on both counts. `collapse_run_output` returns
            # the run as ONE line, so a bare subject name would match this test's own seeding;
            # and the label has to end where the name does, or `hello` reads its verdict off
            # `reviewed hello-world (…)` — a snap this scenario never touches, which another
            # one leaves legitimately diverged. flatpak labels its items by REF, so the
            # application id is only a witness with the ref's own separator after it.
            presented = (
                (apt_candidate, f"reviewed {apt_candidate} ("),
                (snap_name, f"reviewed {snap_name} ("),
                (application, f"reviewed {application}/"),
                (unowned_path, f"reviewed {unowned_path} ("),
            )
            for subject, phrase in presented:
                assert phrase not in collapsed, (
                    f"the run presented {subject}, which an earlier run of this sequence already converged"
                )
        finally:

            async def clean_the_source() -> None:
                await remove_unowned_marker(pc1_executor, unowned_path)
                await restore_system_refresh_hold(pc1_executor, pc1_prior_hold)

            async def clean_the_target() -> None:
                await remove_unowned_marker(pc2_executor, unowned_path)
                await restore_flatpak_target_baseline(pc2_executor)
                await restore_system_refresh_hold(pc2_executor, pc2_prior_hold)

            await cleanup_in_parallel(clean_the_source(), clean_the_target())


class TestAHandInstalledItemIsKeptUpToDate:
    """#207's own mechanism, against a real filesystem: an item BOTH machines hold is
    compared on the version each one reports, and a difference converges by replaying the
    source's install-or-update snippet (`PKG-FR-MANUAL-VERSION`,
    `PKG-FR-MANUAL-CONVERGE-LOOP`, `PKG-FR-VERSION-SNIPPET`).

    Only a VM can carry this. The unit tests prove the diff and the loop against a mocked
    executor, which is exactly where they prove least: what is at stake here is that a body
    the user wrote actually RUNS on both machines during `plan()`, that its stdout is what
    the comparison reads, and that the version read back AFTER the replay is the target's
    own new state rather than the plan's memory of it.

    The subject is an unowned path under `/opt` because that is the one job with no package
    manager to ask: its version is whatever its own `version_body` prints, so this run
    exercises the snippet path end to end. The three manager-backed jobs read `dpkg-query`,
    `snap list` and `flatpak list` instead, and those readings are covered where they are
    cheap — by the removal run below, which needs the same listings to find its subjects.

    One sync. The witness that the version snippet ran on a machine is a line it appends to
    a file of its own (`VERSION_WITNESS_PATH`), which makes THIS snippet deliberately not
    read-only. That is a test fixture, not an example: a real one must change nothing, which
    is the obligation `PKG-FR-VERSION-SNIPPET` puts on its author and which pc-switcher
    cannot check. Reading the run's own log instead would prove only that a command was
    traced.
    """

    async def test_the_installed_version_snippet_runs_on_both_machines_and_drives_convergence(
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """G163, G172, G178 — pc1 holds the subject at 2.0 and pc2 at 1.0, with one registry
        entry whose two bodies are the whole of what the run has to work with.

        The item is presented as a change rather than an install: both machines have the
        path, so presence says nothing and only the two version strings differ. Approving it
        replays pc1's install-or-update body on pc2, after which pc2's own file reads 2.0 —
        and the run reports success only because the version was read AGAIN afterwards and
        agreed, which is what separates convergence from a command that exited 0.

        Both machines carry the witness, since the version body runs on each of them while
        the run is still planning. pc2 carries it more than once — the converge loop asks it
        again after the replay — so the assertion is presence, not a count.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        item_id = unowned_item_id(VERSION_SUBJECT_PATH)
        try:
            await finish_both(
                create_versioned_unowned_marker(pc1_executor, VERSION_SUBJECT_PATH, "2.0"),
                create_versioned_unowned_marker(pc2_executor, VERSION_SUBJECT_PATH, "1.0"),
            )
            await finish_both(clear_version_witness(pc1_executor), clear_version_witness(pc2_executor))
            await author_snippet(
                pc1_executor,
                item_id,
                VERSION_SUBJECT_PATH,
                install_snippet_body("2.0"),
                version_body=version_snippet_body(),
            )

            # The precondition, asserted rather than assumed: a pc2 already at 2.0 would
            # produce no item and every assertion below would pass for the wrong reason.
            before = await marker_version(pc2_executor, VERSION_SUBJECT_PATH)
            assert before == "1.0", f"pc2 was seeded at {before!r}, so there is no version difference to converge"

            await write_package_sync_config(pc1_executor, manual_installs_sync=True)
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment(item_id)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=600.0,
                login_shell=True,
            )
            assert sync_result.success, (
                "the run must succeed: its one item was approved and its snippet brings pc2 to pc1's version.\n"
                f"stdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            after = await marker_version(pc2_executor, VERSION_SUBJECT_PATH)
            assert after == "2.0", (
                f"pc2 still reads {after!r}: the version difference was not converged by replaying pc1's "
                "install-or-update snippet"
            )
            source_ran, target_ran = await finish_both(witness_ran_on(pc1_executor), witness_ran_on(pc2_executor))
            assert source_ran, "the installed-version snippet never ran on pc1, so nothing read the source's version"
            assert target_ran, "the installed-version snippet never ran on pc2, so nothing read the target's version"
        finally:
            await cleanup_in_parallel(
                remove_unowned_marker(pc1_executor, VERSION_SUBJECT_PATH),
                remove_unowned_marker(pc2_executor, VERSION_SUBJECT_PATH),
            )
            await cleanup_in_parallel(clear_version_witness(pc1_executor), clear_version_witness(pc2_executor))


class TestRemovingWhatTheSourceDropped:
    """#207's other mechanism: software only the target holds, that the target's OWN
    detector claims there, is removed by its own ecosystem (`PKG-FR-MANUAL-REMOVE`).

    Three jobs in one sync, because the claim is the same in each and a `pc-switcher sync`
    costs 30-40s whatever it converges (#216). Each subject is real and each removal is the
    real command: `apt-get remove` against a `.deb` built and installed by hand on pc2,
    `snap remove` against a snap `snap try` put there, and `rm --recursive --force` against
    an unowned directory under `/opt`. The witnesses are pc2's own dpkg, snapd and
    filesystem.

    A mocked executor cannot carry this at all: what is at stake is that the TARGET's own
    package managers report these three as software no repository, store or remote can
    supply — the reading that makes them this job's to remove rather than another's — and
    that the commands issued actually take them off the machine.
    """

    async def test_each_job_removes_its_own_kind_of_finding_from_the_target(
        self,
        pc1_executor: BashLoginRemoteExecutor,
        pc2_executor: BashLoginRemoteExecutor,
        pc1_with_pcswitcher_mod: BashLoginRemoteExecutor,
        pc2_with_pcswitcher: BashLoginRemoteExecutor,
        reset_pcswitcher_state: None,
    ) -> None:
        """G160, G168, G170, G176, G177 — pc2 holds three things pc1 does not, one per job,
        each of a kind its own manager cannot reproduce.

        Approving all three takes them off pc2: the package leaves dpkg's installed set
        without being purged, the sideload leaves `snap list`, and the directory is gone from
        the filesystem. Nothing on pc1 is touched, which is what a removal direction means
        here — the source states the intent and the target carries it out.

        The `.deb` is built on pc2 rather than promoted with `apt-mark manual`: a repository
        package is reproducible, so this job would correctly refuse to remove it, and the
        test would pass while proving the opposite of its claim.
        """
        _ = (pc1_with_pcswitcher_mod, pc2_with_pcswitcher, reset_pcswitcher_state)

        deb_item = UnreproducibleItem(
            origin="apt-no-candidate", identifier=REMOVAL_SUBJECT_DEB, label=REMOVAL_SUBJECT_DEB
        ).item_id
        snap_item = UnreproducibleItem(
            origin="snap-sideload", identifier=REMOVAL_SUBJECT_SNAP, label=REMOVAL_SUBJECT_SNAP
        ).item_id
        path_item = unowned_item_id(REMOVAL_SUBJECT_PATH)

        try:
            base = await installed_base_snap(pc2_executor)
            await install_local_deb(pc2_executor, REMOVAL_SUBJECT_DEB)
            await create_sideloaded_snap(pc2_executor, REMOVAL_SUBJECT_SNAP_DIR, REMOVAL_SUBJECT_SNAP, base)
            await create_unowned_marker(pc2_executor, REMOVAL_SUBJECT_PATH)

            # The preconditions, asserted rather than assumed: a subject that never landed
            # would make every assertion below pass without a removal having happened.
            has_deb, has_path = await finish_both(
                dpkg_has(pc2_executor, REMOVAL_SUBJECT_DEB), path_exists(pc2_executor, REMOVAL_SUBJECT_PATH)
            )
            assert has_deb, f"{REMOVAL_SUBJECT_DEB} was not installed on pc2, so there is no removal to observe"
            assert has_path, f"{REMOVAL_SUBJECT_PATH} is not on pc2, so there is no removal to observe"
            assert await snap_revision(pc2_executor, REMOVAL_SUBJECT_SNAP), (
                f"{REMOVAL_SUBJECT_SNAP} is not installed on pc2, so there is no removal to observe"
            )

            await write_package_sync_config(
                pc1_executor, manual_deb_sync=True, manual_snap_sync=True, manual_installs_sync=True
            )
            decisions = {
                deb_item: Decision.APPLY,
                snap_item: Decision.APPLY,
                path_item: Decision.APPLY,
            }
            sync_result = await pc1_executor.run_command(
                f"{SKIP_INSTALL_ON_TARGET} {automation_env_assignment_multi(decisions)}"
                f" pc-switcher sync pc2 --yes --allow-first-sync",
                timeout=900.0,
                login_shell=True,
            )
            assert sync_result.success, (
                "the run must succeed: every item it holds was approved and every removal is one its own "
                f"manager can carry out.\nstdout: {sync_result.stdout}\nstderr: {sync_result.stderr}"
            )

            deb_left, path_left = await finish_both(
                dpkg_has(pc2_executor, REMOVAL_SUBJECT_DEB), path_exists(pc2_executor, REMOVAL_SUBJECT_PATH)
            )
            assert not deb_left, f"{REMOVAL_SUBJECT_DEB} is still installed on pc2: `apt-get remove` did not run"
            assert not path_left, f"{REMOVAL_SUBJECT_PATH} is still on pc2: the path was not deleted"
            assert await snap_revision(pc2_executor, REMOVAL_SUBJECT_SNAP) is None, (
                f"{REMOVAL_SUBJECT_SNAP} is still installed on pc2: `snap remove` did not run"
            )
        finally:
            await cleanup_in_parallel(
                purge_local_deb(pc2_executor, REMOVAL_SUBJECT_DEB),
                remove_sideloaded_snap(pc2_executor, REMOVAL_SUBJECT_SNAP_DIR, REMOVAL_SUBJECT_SNAP),
                remove_unowned_marker(pc2_executor, REMOVAL_SUBJECT_PATH),
            )
