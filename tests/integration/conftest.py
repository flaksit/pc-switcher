"""Integration test fixtures for pc-switcher.

These tests require VM infrastructure. They are skipped if environment
variables are not configured.

VM provisioning (lock acquisition, readiness check, and reset) is handled
by the test launcher script (run-integration-tests.sh) before pytest runs.

Fixtures provided:
- pc1_connection: SSH connection to pc1 test VM
- pc2_connection: SSH connection to pc2 test VM
- pc1_executor: BashLoginRemoteExecutor for pc1 (= RemoteExecutor with login shell environment)
- pc2_executor: BashLoginRemoteExecutor for pc2 (= RemoteExecutor with login shell environment)
- pc1_with_pcswitcher_mod: pc1 executor with pc-switcher installed from current branch
- pc2_with_pcswitcher: pc2 executor with pc-switcher installed from current branch (for back-sync tests)
- pc2_without_pcswitcher_fn: pc2 executor with pc-switcher uninstalled (clean target)
- pc2_with_old_pcswitcher_fn: pc2 executor with old pc-switcher version (upgrade testing)
- reset_pcswitcher_state: resets pc-switcher state on both VMs (config + data, for test isolation)
- vm_test_fixtures: both VMs carry the package-manager subjects the package-sync tests operate on
- package_sync_subjects: module-scoped gate on vm_test_fixtures, for the package-sync modules
- apt_subjects: the apt packages a package-sync module diverges, selected once per module
"""

from __future__ import annotations

import asyncio
import functools
import itertools
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Generator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, overload

import asyncssh
import pytest

from pcswitcher.btrfs_snapshots import delete_all_snapshots
from pcswitcher.executor import BashLoginRemoteExecutor, RemoteExecutor
from pcswitcher.install import get_install_with_script_command_line
from pcswitcher.models import CommandResult
from pcswitcher.redaction import redact_credentials
from pcswitcher.version import Release, Version, find_one_version, get_releases, get_this_version

if TYPE_CHECKING:
    from tests.integration.jobs.package_sync_scenario import AptSubjects

REQUIRED_ENV_VARS = [
    "HCLOUD_TOKEN",
    "PC_SWITCHER_TEST_PC1_HOST",
    "PC_SWITCHER_TEST_PC2_HOST",
    "PC_SWITCHER_TEST_USER",
]


# Every integration test must declare where it belongs in CI's topic-based selection
# (tests/integration/scripts/select-ci-tests.sh): an area marker, `smoke`, or
# `area_core` for the core sync spine (locking, sync history, logging, init, interrupts).
# Enforced at collection so a new test file cannot silently fall outside topic runs.
# A test may carry several: a test touching two areas runs whenever either is
# selected, since the workflow selects with an `or` expression over the markers.
_CI_SELECTION_MARKERS = {"smoke", "area_package", "area_install", "area_btrfs", "area_folder", "area_core"}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Auto-apply integration marker and require a CI-selection marker on each test."""
    integration_marker = pytest.mark.integration

    unmapped: list[str] = []
    for item in items:
        if "/integration/" not in str(item.fspath):
            continue
        # Auto-apply integration marker to all tests in tests/integration/
        item.add_marker(integration_marker)

        markers = {marker.name for marker in item.iter_markers()}
        if "benchmark" not in markers and not (markers & _CI_SELECTION_MARKERS):
            unmapped.append(item.nodeid)

    if unmapped:
        raise pytest.UsageError(
            "Integration tests without a CI-selection marker "
            f"({', '.join(sorted(_CI_SELECTION_MARKERS))}); "
            'see "CI test selection" in docs/dev/testing-guide.md:\n  ' + "\n  ".join(unmapped)
        )


def purge_subvolume_script(path: str) -> str:
    """Shell fragment: best-effort delete of `path` and of every subvolume nested inside it.

    Nested subvolumes go first — btrfs refuses to delete a subvolume that still contains one.

    Returned as a fragment rather than run here so callers can append whatever they do next
    (create the subvolume, `rm --recursive`) into a single remote command: every separate
    `run_command` pays a full SSH round trip and login-shell startup. It contains no single
    quotes, so it embeds directly in the caller's `sudo sh -c '...'`, and it needs that
    wrapper because the `xargs`-driven delete has to run as root too.

    Each step is best-effort and separated by `;`: the goal is a clean slate, and a path
    that was already absent is success, not an error to report.
    """
    return (
        f"btrfs subvolume list -o {path} 2>/dev/null | "
        'awk "{print \\$NF}" | '
        "xargs --no-run-if-empty -I {} btrfs subvolume delete /{}; "
        f"btrfs subvolume delete {path} 2>/dev/null"
    )


# ---------------------------------------------------------------------------------
# Live progress and failure reporting.
#
# This suite runs inside a CI step with a wall-clock timeout, and pytest writes its
# FAILURES section and its durations table only when the whole session ENDS. A step killed
# mid-suite therefore loses the diagnosis of every failure that had already happened --
# which is how the #208 D9 verdict was lost: the test had failed, but the uploaded log held
# only the live progress tail. The hooks below emit each failure, and each test's start and
# elapsed time, at the moment they exist, so whatever the log holds when the process dies
# is already the full story up to that point.
#
# stderr, not stdout: the workflow merges the two (`2>&1 | tee`), and stderr is unbuffered
# in Python regardless of whether the destination is a pipe, so nothing sits in a buffer
# waiting for a flush that a SIGKILL will never allow. (run-integration-tests.sh also sets
# PYTHONUNBUFFERED=1, which covers pytest's own stdout writes.)
# ---------------------------------------------------------------------------------

_TEST_START_MONOTONIC: dict[str, float] = {}


def _clock() -> str:
    return datetime.now(UTC).strftime("%H:%M:%S")


def pytest_runtest_logstart(nodeid: str, location: tuple[str, int | None, str]) -> None:
    """Name the test that is STARTING, timestamped, so a killed run still identifies
    exactly which test was in flight when the clock ran out.
    """
    _ = location
    _TEST_START_MONOTONIC[nodeid] = time.monotonic()
    # Leading newline: pytest's own `-v` progress line is written without one and would
    # otherwise be glued to this.
    print(f"\n[it {_clock()}] START {nodeid}", file=sys.stderr, flush=True)


def pytest_runtest_logfinish(nodeid: str, location: tuple[str, int | None, str]) -> None:
    """Per-test elapsed time as it completes -- the same information `--durations` gives,
    except this survives a session that never reaches its summary.
    """
    _ = location
    started = _TEST_START_MONOTONIC.pop(nodeid, None)
    elapsed = f"{time.monotonic() - started:.1f}s" if started is not None else "?"
    print(f"\n[it {_clock()}] END   {nodeid} ({elapsed})", file=sys.stderr, flush=True)
    if os.environ.get(_TIMING_ENV):
        _flush_timing(nodeid)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Dump a failure's full detail immediately instead of waiting for the FAILURES
    section. Covers setup, call and teardown phases; duplicating the end-of-run summary
    when the session does finish is a deliberate, cheap trade for never losing it.
    """
    if not report.failed:
        return
    banner = "=" * 30
    print(f"\n{banner} FAILURE ({report.when}) {banner}", file=sys.stderr)
    print(f"{report.nodeid}", file=sys.stderr)
    print(report.longreprtext or "<no traceback available>", file=sys.stderr)
    print("=" * 79, file=sys.stderr, flush=True)


@pytest.fixture(scope="session", autouse=True)
def _check_integration_env_vars() -> None:  # pyright: ignore[reportUnusedFunction]
    """Session-scoped fixture to check integration test environment variables.

    Exit the test session if any required environment variable is missing.
    """
    missing_vars = [var for var in REQUIRED_ENV_VARS if not os.getenv(var)]
    if missing_vars:
        pytest.exit(
            f"Integration tests require VM environment. "
            f"Missing: {', '.join(missing_vars)}. "
            f"Run unit tests only with: uv run pytest tests/unit tests/contract",
            1,
        )


#: Set to any non-empty value to have each test report where its wall clock went. Off by
#: default: it wraps every command the suite issues, and its only purpose is deciding what
#: to optimise next (#216), not proving anything about the product.
_TIMING_ENV = "PCSWITCHER_IT_TIMING"

#: Path to write one JSON object per remote operation to, when timing is on. Aggregating a
#: whole run needs the samples, not the per-test summary the console gets.
_TIMING_FILE_ENV = "PCSWITCHER_IT_TIMING_FILE"

#: A `pc-switcher sync` INVOCATION, for splitting the runs from everything a test does around
#: them. The target argument is part of the pattern so that a command merely carrying the
#: phrase -- a config or registry body written with `printf`, say -- is not counted as a run.
_SYNC_INVOCATION = re.compile(r"pc-switcher sync +(?:pc\d|\d{1,3}\.\d)")

#: Reads the newest sync log on the machine that just ran one. Cheap next to the sync itself,
#: and the tests delete the data directory in teardown, so afterwards is too late.
_NEWEST_SYNC_LOG = "cat $(ls -t ~/.local/share/pc-switcher/logs/sync-*.log | head -1)"

#: How many of a sync's individual waits to keep, worst first.
_GAPS_PER_SYNC = 8

#: The disk-space monitor's poll and the trace of what it read. It runs concurrently with
#: whatever job is executing and logs on its own timer, so leaving its lines in the chain
#: would charge the monitor for the work the job was doing while it polled.
_DISK_POLL_EVENTS = ("df --block-size=1", "stdout: Filesystem")

#: Every remote operation of the test in flight: (phase, kind, seconds, target, description).
#: Module-global rather than fixture state because the patch spans the whole session, and
#: fixture setup and teardown are exactly the phases a fixture-scoped recorder would miss.
_timing_samples: list[tuple[str, str, float, str, str]] = []

#: Which part of the test protocol is running, for attributing each sample.
_timing_phase = "setup"

#: A GitHub token, in any of the shapes GitHub issues. The suite injects its API token into
#: a VM's `~/.profile` with a plain `export`, so the command text carries the secret and the
#: timing sink would otherwise persist it. `redact_credentials` covers only URL userinfo,
#: which is a different route into the same file.
_TOKEN_PATTERN = re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}")


def _scrub(text: str) -> str:
    """Strip credentials from a command before it is printed or written to disk."""
    return _TOKEN_PATTERN.sub("***", redact_credentials(text))


def _timing_target(executor: RemoteExecutor) -> str:
    """Which VM an executor talks to, as its peer address (the aggregator maps it to a name)."""
    try:
        peer = executor._conn.get_extra_info("peername")  # pyright: ignore[reportPrivateUsage]  # no public accessor
    except Exception:
        return "?"  # a label is never worth failing a test over
    return str(peer[0]) if isinstance(peer, tuple) and peer else "?"


def _describe_command(cmd: object, *_rest: object) -> str:
    return str(cmd)


def _describe_send_file(local: object, remote: object, *_rest: object) -> str:
    return f"send_file {local} -> {remote}"


def _describe_get_file(remote: object, local: object, *_rest: object) -> str:
    return f"get_file {remote} -> {local}"


async def _record_job_spans(
    executor: RemoteExecutor, run_command: Callable[..., Coroutine[object, object, CommandResult]]
) -> None:
    """Record what each job of the sync that just ran cost, read off that run's own log.

    A sync is one command to the test, so without this the biggest single cost in the suite
    is also the most opaque.

    Each gap between consecutive log lines is credited to the job that logged first, so the
    credits partition the run rather than overlapping: a job's own first-to-last span would
    hand the orchestrator (which logs at both ends) and the disk monitor (which logs
    throughout) the whole run each. The two costs a partition cannot see are the startup
    before the first line and the shutdown after the last; those stay in the sync's own
    command time, which is recorded separately.

    `run_command` is the UNPATCHED method: reading the log is measurement, not work the suite
    would otherwise do, and it must not recurse into the wrapper that called this.
    """
    try:
        result = await run_command(executor, _NEWEST_SYNC_LOG, timeout=30.0, login_shell=False)
        lines = result.stdout.splitlines()
    except Exception:
        return  # a run whose log is already gone still has its command timings

    entries: list[tuple[float, str, str]] = []
    for line in lines:
        try:
            record = json.loads(line)
            stamp = datetime.fromisoformat(record["timestamp"]).timestamp()
        except json.JSONDecodeError, KeyError, TypeError, ValueError:
            continue
        event = str(record.get("event", ""))
        if event.startswith(_DISK_POLL_EVENTS):
            continue
        entries.append((stamp, str(record.get("job", "unattributed")), event))
    entries.sort()

    target = _timing_target(executor)
    credit: dict[str, float] = {}
    gaps: list[tuple[float, str, str]] = []
    for (started, job, event), (next_started, _job, _event) in itertools.pairwise(entries):
        waited = next_started - started
        credit[job] = credit.get(job, 0.0) + waited
        gaps.append((waited, job, event))

    for job, seconds in credit.items():
        _timing_samples.append((_timing_phase, "job", seconds, target, f"job {job}"))
    # The individual waits behind those totals, so a slow job can be read down to the step
    # that made it slow. Only the worst few: a sync logs hundreds of lines, nearly all of
    # them adjacent.
    for waited, job, event in sorted(gaps, reverse=True)[:_GAPS_PER_SYNC]:
        _timing_samples.append((_timing_phase, "gap", waited, target, f"gap {job}: {event}"))


def _install_command_timing() -> None:
    """Time every remote operation `RemoteExecutor` offers, for the rest of the session.

    Patched on the base class, so `BashLoginRemoteExecutor` (what the tests hold) and any
    plain `RemoteExecutor` a fixture builds are both covered. Never uninstalled: the session
    fixture that installs it lives as long as the process, and the samples are only read.
    """

    def wrap(name: str, kind: str, describe: Callable[..., str]) -> None:
        original = getattr(RemoteExecutor, name)  # pyright: ignore[reportAny]  # patched back as-is

        @functools.wraps(original)  # pyright: ignore[reportAny]
        async def timed(self: RemoteExecutor, *args: object, **kwargs: object) -> object:
            started = time.monotonic()
            try:
                result = await original(self, *args, **kwargs)  # pyright: ignore[reportAny]
            finally:
                description = describe(*args)
                _timing_samples.append(
                    (_timing_phase, kind, time.monotonic() - started, _timing_target(self), description)
                )
            if kind == "command" and _SYNC_INVOCATION.search(description):
                await _record_job_spans(self, original)  # pyright: ignore[reportAny]
            return result  # pyright: ignore[reportAny]

        setattr(RemoteExecutor, name, timed)

    wrap("run_command", "command", _describe_command)
    wrap("start_process", "process", _describe_command)
    wrap("send_file", "send_file", _describe_send_file)
    wrap("get_file", "get_file", _describe_get_file)


@pytest.fixture(scope="session", autouse=True)
def _record_where_the_time_went() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    """Install the timing patch for the session, and name the JSONL sink once at the end.

    Inert unless `PCSWITCHER_IT_TIMING` is set: it wraps every command the suite issues, and
    its only purpose is deciding what to optimise next (#216).

    Command time, not wall clock: these tests run independent commands concurrently, so two
    that overlap are each counted whole. What the totals rank is where the work is, which is
    what they are for.
    """
    if not os.environ.get(_TIMING_ENV):
        yield
        return

    _install_command_timing()
    yield
    sink = os.environ.get(_TIMING_FILE_ENV)
    if sink:
        print(f"\n[timing] samples written to {sink}", file=sys.stderr, flush=True)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None]:
    """Attribute what fixtures do to `setup` -- it is where the shared VM state is built."""
    _ = item
    global _timing_phase  # noqa: PLW0603 - one flag, written by the hooks that own the phase
    _timing_phase = "setup"
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None]:
    """Attribute the test body itself to `call`."""
    _ = item
    global _timing_phase  # noqa: PLW0603 - see pytest_runtest_setup
    _timing_phase = "call"
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None]:
    """Attribute fixture cleanup to `teardown` -- the part a test can most often give back."""
    _ = item
    global _timing_phase  # noqa: PLW0603 - see pytest_runtest_setup
    _timing_phase = "teardown"
    return (yield)


def _flush_timing(nodeid: str) -> None:
    """Report the finished test's split, then drain its samples to the JSONL sink.

    Per test rather than per session: a run killed by the CI step timeout still leaves every
    sample it had already taken.
    """
    samples = list(_timing_samples)
    _timing_samples.clear()

    # Job totals and the individual waits behind them are derived from a sync's own log, so
    # they are inside its command time -- kept out of both totals, and reported separately.
    jobs = [sample for sample in samples if sample[1] == "job"]
    commands = [sample for sample in samples if sample[1] not in {"job", "gap"}]
    syncs = [sample for sample in commands if _SYNC_INVOCATION.search(sample[4])]
    around = [sample for sample in commands if not _SYNC_INVOCATION.search(sample[4])]
    print(
        f"\n[timing] {nodeid}: "
        f"{sum(sample[2] for sample in syncs):.1f}s in {len(syncs)} sync(s), "
        f"{sum(sample[2] for sample in around):.1f}s in {len(around)} other operation(s)",
        file=sys.stderr,
        flush=True,
    )
    for _phase, _kind, duration, _target, description in sorted(jobs, key=lambda s: -s[2])[:5]:
        print(f"[timing]   {duration:6.1f}s  {description}", file=sys.stderr, flush=True)
    for _phase, _kind, duration, _target, description in sorted(around, key=lambda s: -s[2])[:5]:
        summary = _scrub(" ".join(description.split()))[:110]
        print(f"[timing]     {duration:6.1f}s  {summary}", file=sys.stderr, flush=True)

    sink = os.environ.get(_TIMING_FILE_ENV)
    if not sink:
        return
    with Path(sink).open("a", encoding="utf-8") as stream:
        for phase, kind, duration, target, description in samples:
            stream.write(
                json.dumps(
                    {
                        "nodeid": nodeid,
                        "phase": phase,
                        "kind": kind,
                        "seconds": round(duration, 3),
                        "target": target,
                        "command": _scrub(" ".join(description.split())),
                    }
                )
                + "\n"
            )


@pytest.fixture(scope="module")
async def _pc1_connection() -> AsyncIterator[asyncssh.SSHClientConnection]:  # pyright: ignore[reportUnusedFunction]
    """SSH connection to pc1 test VM.

    Module-scoped: shared across all tests in a module for efficiency.
    Each test module gets its own connection instance.

    Uses default ~/.ssh/known_hosts - key is established by reset-vm.sh via ssh_accept_new.
    Uses keepalive to prevent connection going stale during long-running operations.
    """
    host = os.environ["PC_SWITCHER_TEST_PC1_HOST"]
    user = os.environ["PC_SWITCHER_TEST_USER"]

    async with asyncssh.connect(
        host,
        username=user,
        keepalive_interval=15,
        keepalive_count_max=3,
    ) as conn:
        yield conn


@pytest.fixture(scope="module")
async def _pc2_connection() -> AsyncIterator[asyncssh.SSHClientConnection]:  # pyright: ignore[reportUnusedFunction]
    """SSH connection to pc2 test VM.

    Module-scoped: shared across all tests in a module for efficiency.
    Each test module gets its own connection instance.

    Uses default ~/.ssh/known_hosts - key is established by reset-vm.sh via ssh_accept_new.
    Uses keepalive to prevent connection going stale during long-running operations.
    """
    host = os.environ["PC_SWITCHER_TEST_PC2_HOST"]
    user = os.environ["PC_SWITCHER_TEST_USER"]

    async with asyncssh.connect(
        host,
        username=user,
        keepalive_interval=15,
        keepalive_count_max=3,
    ) as conn:
        yield conn


@pytest.fixture(scope="module")
async def pc1_executor(_pc1_connection: asyncssh.SSHClientConnection) -> BashLoginRemoteExecutor:
    """Executor for running commands on pc1 with login shell enabled by default.

    Module-scoped: shared across all tests in a module.
    Tests must clean up their own artifacts and not modify executor state.

    Returns BashLoginRemoteExecutor which wraps all commands in bash login shell,
    ensuring PATH includes ~/.local/bin for user-installed tools (uv, pc-switcher).
    Commands use login_shell=True by default but can be overridden with login_shell=False
    for system commands.

    Also sets up GITHUB_TOKEN on pc1 if available to avoid GitHub API rate limiting.
    """
    executor = BashLoginRemoteExecutor(_pc1_connection)
    await set_github_token_env_var(executor)
    return executor


@pytest.fixture(scope="module")
async def pc2_executor(_pc2_connection: asyncssh.SSHClientConnection) -> BashLoginRemoteExecutor:
    """Executor for running commands on pc2 with login shell enabled by default.

    Module-scoped: shared across all tests in a module.
    Tests must clean up their own artifacts and not modify executor state.

    Returns BashLoginRemoteExecutor which wraps all commands in bash login shell,
    ensuring PATH includes ~/.local/bin for user-installed tools (uv, pc-switcher).
    Commands use login_shell=True by default but can be overridden with login_shell=False
    for system commands.

    Also sets up GITHUB_TOKEN on pc2 if available to avoid GitHub API rate limiting.
    """
    executor = BashLoginRemoteExecutor(_pc2_connection)
    await set_github_token_env_var(executor)
    return executor


_VM_TEST_FIXTURES_SCRIPT = Path(__file__).parent / "scripts" / "internal" / "vm-test-fixtures.sh"
_VM_TEST_FIXTURES_REMOTE_PATH = "/tmp/pcswitcher-vm-test-fixtures.sh"


async def ensure_vm_test_fixtures(executor: BashLoginRemoteExecutor, *, install_app: bool) -> None:
    """Create the package-manager subjects the suite operates on (`vm-test-fixtures.sh`).

    Tests that need a snap or a flatpak to hold, diverge, remove or reinstall must own
    one; a stock Ubuntu 24.04 VM owns neither. Provisioning bakes these into the baseline
    snapshot, so on a current baseline this is a handful of presence checks. Running it
    from here as well is what makes the suite independent of when the baseline was last
    built: against an older one it creates the subjects itself rather than leaving tests
    without a subject to work on.

    `install_app` maps to the script's `--with-app` and belongs to the SOURCE machine
    only: the flatpak application is what makes source and target genuinely diverge, so
    the target must not carry it (the script actively removes it there).
    """
    await executor.send_file(_VM_TEST_FIXTURES_SCRIPT, _VM_TEST_FIXTURES_REMOTE_PATH)
    args = " --with-app" if install_app else ""
    result = await executor.run_command(
        f"bash {_VM_TEST_FIXTURES_REMOTE_PATH}{args}",
        login_shell=False,
        # Generous: on a baseline that predates the current fixture version this installs
        # snaps and a Flathub runtime (~2.8 GB deployed) from scratch. On a current
        # baseline it is a handful of local queries and returns in under a second.
        timeout=1800.0,
    )
    assert result.success, (
        f"Failed to create the VM test fixtures ({_VM_TEST_FIXTURES_SCRIPT.name}).\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


@pytest.fixture(scope="module")
async def vm_test_fixtures(
    pc1_executor: BashLoginRemoteExecutor,
    pc2_executor: BashLoginRemoteExecutor,
) -> None:
    """Both VMs carry the current package-manager test fixtures before the module runs."""
    await asyncio.gather(
        ensure_vm_test_fixtures(pc1_executor, install_app=True),
        ensure_vm_test_fixtures(pc2_executor, install_app=False),
    )


@pytest.fixture(scope="module")
async def package_sync_subjects(vm_test_fixtures: None) -> None:
    """Every package-sync test operates on a real snap or flatpak, so both VMs must own one
    before any of them runs (`vm_test_fixtures`).
    """
    _ = vm_test_fixtures


@pytest.fixture(scope="module")
async def apt_subjects(pc1_executor: BashLoginRemoteExecutor, pc2_executor: BashLoginRemoteExecutor) -> AptSubjects:
    """The module's apt subjects: the pinned `FIXTURE_APT_SUBJECTS`, once both machines are
    confirmed to carry them (one `dpkg-query` each).

    Confirmed, not selected. `vm-test-fixtures.sh` installs these packages on both machines
    and provisioning bakes them into the baseline, so a missing one is a stale baseline and
    fails naming the package and that script -- the same way a missing snap or flatpak
    subject fails.

    Nothing is put back. `run-integration-tests.sh` replaces both VMs' subvolumes with their
    baseline btrfs snapshots and reboots before every run, so where these packages end up is
    not something the tests owe the machines. Within a run each test converges to the state
    IT needs (`ensure_absent`, `ensure_installed_and_manual`), which is a read whenever the
    previous scenario already left it that way.
    """
    # Imported here rather than at module scope: `package_sync_scenario` imports
    # `write_pcswitcher_config` from this file, so a top-level import would be a cycle.
    from tests.integration.jobs.package_sync_scenario import (  # noqa: PLC0415
        FIXTURE_APT_SUBJECTS,
        assert_apt_subjects_present,
    )

    _ = await asyncio.gather(assert_apt_subjects_present(pc1_executor), assert_apt_subjects_present(pc2_executor))
    return FIXTURE_APT_SUBJECTS


@pytest.fixture(scope="session")
def current_git_branch() -> str:
    """Get the current git branch name, falling back to 'main' if not in a git repo."""

    head_ref = os.environ.get("GITHUB_HEAD_REF")
    if head_ref:
        return head_ref

    ref_name = os.environ.get("GITHUB_REF_NAME")
    if ref_name:
        return ref_name

    try:
        branch_result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        branch = branch_result.stdout.strip()
        if branch == "HEAD":
            pytest.fail("Detached HEAD state detected; please run tests from a branch.")
            # commit_result = subprocess.run(
            #     ["git", "rev-parse", "HEAD"],
            #     capture_output=True,
            #     text=True,
            #     check=True,
            # )
            # return commit_result.stdout.strip()
        return branch
    except subprocess.CalledProcessError, FileNotFoundError:
        # Not a git repository or git not installed; default to 'main'
        return "main"


async def get_installed_version(executor: BashLoginRemoteExecutor) -> Version:
    """Get the currently installed pc-switcher version."""
    result = await executor.run_command("pc-switcher --version", timeout=10.0)
    assert result.success, f"Failed to get version: {result.stderr}"
    # Parse version from CLI output (handles both PEP440 and SemVer formats)
    return find_one_version(result.stdout)


@pytest.fixture(scope="session")
def github_releases_desc() -> list[Release]:
    """All non-draft GitHub releases, sorted highest-to-lowest."""
    return sorted(get_releases(include_prereleases=True), key=lambda r: r.version, reverse=True)


@pytest.fixture(scope="session")
def this_release_floor(github_releases_desc: list[Release]) -> Release:
    """The highest GitHub release version."""
    this_version = get_this_version()
    for release in github_releases_desc:
        if release.version <= this_version:
            return release
    pytest.skip("No GitHub release found for this version")


@pytest.fixture(scope="session")
def highest_release(github_releases_desc: list[Release]) -> Release:
    """The highest GitHub release version."""
    try:
        return github_releases_desc[0]
    except IndexError:
        pytest.skip("No GitHub releases found")


@pytest.fixture(scope="session")
def next_highest_release(github_releases_desc: list[Release]) -> Release:
    """The next-highest GitHub release version."""
    try:
        return github_releases_desc[1]
    except IndexError:
        pytest.skip("Need at least two GitHub releases")


async def set_github_token_env_var(executor: BashLoginRemoteExecutor) -> None:
    """Set GITHUB_TOKEN environment variable on remote executor if available locally.

    This helps avoid GitHub API rate limiting during version checks.
    """
    github_token = os.environ.get("GITHUB_TOKEN")
    if github_token:
        # Add GITHUB_TOKEN to ~/.profile so it's available in login shells
        await executor.run_command(
            f'grep --quiet "export GITHUB_TOKEN=" ~/.profile 2>/dev/null || '
            f"echo 'export GITHUB_TOKEN=\"{github_token}\"' >> ~/.profile",
            timeout=10.0,
            login_shell=False,
        )


async def install_pcswitcher_with_script(
    executor: BashLoginRemoteExecutor,
    v: Release | Version | str | None = None,
) -> CommandResult:
    """Install a specific version of pc-switcher using the install script.

    Args:
        v: Release, Version, or branch name to install.
    """
    cmd = get_install_with_script_command_line(v)

    result = await executor.run_command(
        cmd,
        timeout=120.0,
        login_shell=False,
    )
    assert result.success, f"Failed to install version {v or '(main)'}: {result.stderr}"
    return result


@pytest.fixture(scope="session")
def branch_head_commit(current_git_branch: str) -> str:
    """Commit the remote branch points at — the code install.sh installs from.

    Resolved once per session so ensure_pcswitcher_at_branch_head can tell whether a
    VM's installed build already is the branch tip.
    """
    result = subprocess.run(
        ["git", "ls-remote", "origin", f"refs/heads/{current_git_branch}"],
        capture_output=True,
        text=True,
        check=True,
    )
    if not result.stdout.strip():
        pytest.fail(
            f"Branch {current_git_branch!r} does not exist on origin. Push it first: "
            "install fixtures install pc-switcher from the remote branch."
        )
    return result.stdout.split()[0]


async def ensure_pcswitcher_at_branch_head(
    executor: BashLoginRemoteExecutor,
    branch: str,
    head_commit: str,
) -> None:
    """Install pc-switcher from `branch` unless the installed build already is `head_commit`.

    Dev builds stamp the short commit into the version's local part (e.g.
    0.5.1+post.186.dev.0.0ed6a25), so a matching stamp proves the VM already runs the
    branch tip and the ~10s clone+build install can be skipped in favour of a ~1s
    version probe. Any mismatch — nothing installed, an older push, a self-update or
    install-script test having changed the installed version — falls through to a real
    install. A branch tip that is exactly a release tag carries no commit stamp and
    therefore always reinstalls (safe, just slower).

    The stamp's length is git's abbreviation length in the build clone — 7 on the
    fresh clone uv makes, longer in bigger repos — so compare on a 7-char prefix:
    it also matches inside any longer stamp.
    """
    installed = await executor.run_command("pc-switcher --version", timeout=10.0)
    if installed.success and head_commit[:7] in installed.stdout:
        return

    await install_pcswitcher_with_script(executor, branch)

    verify = await executor.run_command("pc-switcher --version", timeout=10.0)
    assert verify.success, f"pc-switcher not accessible after install: {verify.stderr}"


@overload
async def install_pcswitcher_with_uv(executor: BashLoginRemoteExecutor) -> CommandResult: ...


@overload
async def install_pcswitcher_with_uv(executor: BashLoginRemoteExecutor, *, release: Release) -> CommandResult: ...


@overload
async def install_pcswitcher_with_uv(executor: BashLoginRemoteExecutor, *, version: Version) -> CommandResult: ...


@overload
async def install_pcswitcher_with_uv(executor: BashLoginRemoteExecutor, *, ref: str) -> CommandResult: ...


async def install_pcswitcher_with_uv(
    executor: BashLoginRemoteExecutor,
    *,
    release: Release | None = None,
    version: Version | None = None,
    ref: str | None = None,
) -> CommandResult:
    """Install a specific version of pc-switcher using uv tool."""
    if release:
        version_arg = f"@{release.tag}"
    elif version:
        version_arg = f"@v{version.semver_str()}"
    elif ref:
        version_arg = f"@{ref}"
    else:
        version_arg = ""

    result = await executor.run_command(
        f"uv tool install --quiet --quiet git+https://github.com/flaksit/pc-switcher{version_arg}",
        timeout=120.0,
    )
    assert result.success, f"Failed to install version {release} via uv: {result.stderr}"
    return result


async def uninstall_pcswitcher(executor: BashLoginRemoteExecutor) -> None:
    """Uninstall pc-switcher."""
    result = await executor.run_command("command -v uv && uv tool list | grep '^pcswitcher '", timeout=10.0)
    if result.success:
        result = await executor.run_command("uv tool uninstall pcswitcher", timeout=10.0)
        assert result.success, f"Failed to uninstall pc-switcher:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    # Verify pc-switcher is actually gone
    result = await executor.run_command(
        "command -v pc-switcher",
        timeout=1.0,
    )
    assert not result.success, (
        f"pc-switcher should be uninstalled but is still found.\n"
        f"Try running: uv tool list; ls -l --all ~/.local/bin/pc-switcher\n"
        f"stdout: {result.stdout}"
    )


async def _remove_config_and_data(executor: BashLoginRemoteExecutor) -> None:
    """Remove pc-switcher configuration and data directories."""
    await executor.run_command(
        "rm --recursive --force ~/.config/pc-switcher ~/.local/share/pc-switcher",
        timeout=10.0,
    )


async def write_pcswitcher_config(executor: RemoteExecutor, config: str) -> None:
    """Write `config` to a machine's `~/.config/pc-switcher/config.yaml`.

    The config *content* stays with the test that needs it — each one states what that
    test requires of a run — so this only owns the mechanics: create the directory,
    write via a quoted heredoc (no shell expansion of the YAML), fail loudly on error.
    """
    result = await executor.run_command(
        "mkdir --parents ~/.config/pc-switcher"
        f" && cat > ~/.config/pc-switcher/config.yaml << 'CONF_EOF'\n{config}CONF_EOF",
        timeout=10.0,
    )
    assert result.success, f"Failed to write pc-switcher config: {result.stderr}"


async def uninstall_pcswitcher_and_config(executor: BashLoginRemoteExecutor) -> None:
    """Uninstall pc-switcher and remove its configuration."""
    await asyncio.gather(
        uninstall_pcswitcher(executor),
        _remove_config_and_data(executor),
    )


@pytest.fixture(scope="module")
async def pc1_with_pcswitcher_mod(
    pc1_executor: BashLoginRemoteExecutor, current_git_branch: str, branch_head_commit: str
) -> BashLoginRemoteExecutor:
    """Ensure pc-switcher on pc1 is the current branch tip.

    Module-scoped. Skips the install when the VM already runs the branch tip (see
    ensure_pcswitcher_at_branch_head). Does NOT uninstall after tests.

    NOTE: installs from the current git branch to test in-development code.
    The branch must be pushed to origin for this to work.
    """
    await ensure_pcswitcher_at_branch_head(pc1_executor, current_git_branch, branch_head_commit)
    return pc1_executor


@pytest.fixture
async def pc2_without_pcswitcher_fn(
    pc2_executor: BashLoginRemoteExecutor,
) -> BashLoginRemoteExecutor:
    """Provide a clean environment on pc2 without pc-switcher installed.

    WARNING: This fixture wraps pc2_executor and modifies VM state by uninstalling
    pc-switcher. Tests using this fixture MUST NOT use pc2_executor directly in
    parallel, as both operate on the same VM and will interfere with each other.

    Removes pc-switcher installation but keeps test infrastructure intact.
    Useful for testing fresh installs on a clean target.

    Cleanup: Captures initial state and restores it after the test to avoid affecting
    other tests in the same test session.
    """
    await uninstall_pcswitcher_and_config(pc2_executor)
    return pc2_executor


@pytest.fixture
async def pc2_with_old_pcswitcher_fn(
    pc2_without_pcswitcher_fn: BashLoginRemoteExecutor,
    next_highest_release: Release,
) -> BashLoginRemoteExecutor:
    """Provide pc2 with an older version of pc-switcher.

    WARNING: This fixture wraps pc2_executor and modifies VM state by installing
    an older version of pc-switcher. Tests using this fixture MUST NOT use pc2_executor
    directly in parallel, as both operate on the same VM and will interfere with each
    other.

    Uninstalls current pc-switcher and installs an older release.
    Useful for testing upgrade scenarios.

    Cleanup: Captures initial state and restores it after the test to avoid affecting
    other tests in the same test session.
    """
    await install_pcswitcher_with_script(pc2_without_pcswitcher_fn, next_highest_release)

    return pc2_without_pcswitcher_fn


@pytest.fixture
async def pc2_with_pcswitcher(
    pc2_executor: BashLoginRemoteExecutor, current_git_branch: str, branch_head_commit: str
) -> BashLoginRemoteExecutor:
    """Ensure pc-switcher on pc2 is the current branch tip — same version as pc1,
    which is required for back-sync tests.

    Function-scoped, but skips the install when the VM already runs the branch tip
    (see ensure_pcswitcher_at_branch_head), so only the first user per session — and
    any test after one that changed the installed version — pays for a real install.

    WARNING: This fixture wraps pc2_executor and modifies VM state.
    Tests using this fixture MUST NOT use pc2_executor directly in parallel,
    as both operate on the same VM and will interfere with each other.

    NOTE: installs from the current git branch to test in-development code.
    The branch must be pushed to origin for this to work.
    """
    await ensure_pcswitcher_at_branch_head(pc2_executor, current_git_branch, branch_head_commit)
    return pc2_executor


@pytest.fixture
async def reset_pcswitcher_state(
    pc1_executor: BashLoginRemoteExecutor,
    pc2_executor: BashLoginRemoteExecutor,
) -> AsyncIterator[None]:
    """Reset pc-switcher state on both VMs before and after each test.

    Function-scoped fixture that ensures test isolation by:
    - Removing config and data directories (sync-history.json, logs, etc.)
    - Deleting all pc-switcher btrfs snapshots

    This fixture should be used by all tests that run `pc-switcher sync`.
    Tests/fixtures that need config should create it after this runs.

    Cleanup runs both BEFORE (setup) and AFTER (teardown) the test to ensure
    clean state and proper cleanup even if tests fail.
    """

    async def cleanup() -> None:
        await asyncio.gather(
            _remove_config_and_data(pc1_executor),
            _remove_config_and_data(pc2_executor),
            delete_all_snapshots(pc1_executor),
            delete_all_snapshots(pc2_executor),
        )

    # Setup: clean before test
    await cleanup()

    yield

    # Teardown: clean after test
    await cleanup()
