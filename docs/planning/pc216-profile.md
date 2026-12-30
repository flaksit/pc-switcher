# Where the integration suite spends its time

Measured 2026-08-05 on the pc-216 branch (70 integration tests), to decide what to attack for #216. Every number below is measured, not estimated; where something is inferred it says so.

## Method

Three sources:

- **CI history** — the last 12 uploaded `pytest-output.log` artifacts. Per-test wall clock from the `[it …] END` lines, which the conftest reporting hooks emit live.
- **One instrumented full run** — `PCSWITCHER_IT_TIMING=1` with a JSONL sink (see "Profiling an integration run" in `docs/dev/testing-guide.md`), 70 tests, all passing. Times every remote operation and attributes it to the test and to setup/call/teardown.
- **Four instrumented subset runs** — the same four heavy tests (`test_end_to_end_sync.py`, three `test_package_sync.py` classes), used to develop and then apply the per-job attribution inside a sync.

Counting rules that matter when reading the tables:

- **Command time, not wall clock.** Concurrent operations are each counted whole, so totals can exceed the run's duration. They rank where work is; they do not sum to it.
- A **sync** is a command matching `pc-switcher sync <host>`. Commands that merely carry the phrase (a registry body written with `printf`) are excluded.
- **Per-job cost inside a sync** is a partition: each gap between consecutive log lines is credited to the job that logged first. The disk monitor's periodic `df` poll is excluded from the chain — it logs on its own timer while another job works, and would otherwise be charged for that job's time.

## Headline

| | |
|---|---|
| Full run, instrumented, local | 19.2 min (70 tests) |
| Full run, recent CI | 21.1 / 22.5 / 26.1 min (3 runs, same suite) |
| Full run, CI before the suite shrank to 70 | 34–38 min (94–96 tests) |
| Remote-operation time in the full run | 1174 s over 1123 operations |
| Wall clock of the same run | 1150 s |

Remote-operation time ≈ wall clock: **the suite is not waiting on the test runner, it is waiting on the VMs**, one operation at a time for the most part. Only 88 s of wall clock is covered by no remote operation at all, and 63 s of that is a single test (below).

Split of that 1174 s:

| | time | share | count |
|---|---|---|---|
| `pc-switcher sync` runs | 520 s | 44% | 32 |
| everything the tests do around them | 654 s | 56% | 1091 |

By test phase: call 984 s, fixture setup 178 s, fixture teardown 12 s.

## Per CI selection

Measured from the instrumented full run, summing the tests each marker expression selects.

| selection | tests | wall | syncs | sync time | remote ops | of which fixture setup |
|---|---|---|---|---|---|---|
| full | 70 | 19.2 min | 32 | 8.7 min | 1123 | 178 s |
| `smoke` | 18 | 3.4 min | 2 | 2.2 min | 210 | 38 s |
| `smoke or area_package` | 30 | 12.4 min | 19 | 7.5 min | 696 | 81 s |
| `smoke or area_core` | 34 | 7.2 min | 14 | 3.2 min | 507 | 90 s |
| `smoke or area_install` | 37 | 7.8 min | 5 | 3.2 min | 392 | 102 s |
| `smoke or area_btrfs` | 26 | 4.4 min | 3 | 2.6 min | 359 | 49 s |
| `smoke or area_folder` | 19 | 4.2 min | 3 | 2.6 min | 277 | 48 s |

Two caveats: these are lower bounds, because a module-scoped fixture whose cost currently lands on a test that a selection drops gets paid by whichever selected test comes first; and every run adds the fixed overhead below.

`smoke` alone is 3.4 min of which 2.2 min is two syncs — the e2e pipeline test carries `smoke`, so every topic-scoped CI run pays for it.

## Fixed overhead per run

| step | time |
|---|---|
| acquire the integration lock | 8 s |
| reset both VMs to baseline (in parallel) | 23 s |
| CI job before pytest starts (checkout, uv, hcloud, provision check) | ~2 min |

Small next to the suite: shortening the tests is the only thing that moves the number.

## Per module

| module | wall | tests | syncs | sync time |
|---|---|---|---|---|
| `jobs/test_package_sync.py` | 493 s | 11 | 16 | 291 s |
| `test_end_to_end_sync.py` | 198 s | 1 | 2 | 129 s |
| `test_interrupt_integration.py` | 93 s | 8 | 2 | 0 s |
| `jobs/test_install_on_target_job.py` | 89 s | 4 | 2 | 37 s |
| `test_self_update.py` | 81 s | 10 | 0 | 0 s |
| `test_dry_run.py` | 46 s | 1 | 1 | 28 s |
| `test_installation_script.py` | 45 s | 4 | 0 | 0 s |
| `test_sync_order_gates.py` | 39 s | 2 | 7 | 23 s |
| everything else (7 modules) | 66 s | 29 | 2 | 12 s |

## Slowest tests

The top 12 tests are 74% of the run.

| test | wall | syncs | sync time | other ops | other time |
|---|---|---|---|---|---|
| `test_full_sync_pipeline_both_directions` | 198 s | 2 | 129 s | 152 | 111 s |
| `test_each_job_alone_converges_its_own_manager_and_the_fifth_run_moves_nothing` | 98 s | 5 | 84 s | 72 | 25 s |
| `test_the_vendor_repository_travels_and_then_loses_to_a_rival_on_the_target` | 81 s | 2 | 48 s | 28 | 34 s |
| `test_approved_removals_take_the_key_the_snapshot_and_only_the_approved_collateral` | 74 s | 1 | 34 s | 37 | 44 s |
| `test_a_recorded_skip_always_survives_a_forced_apply_in_either_direction` | 73 s | 3 | 46 s | 36 | 36 s |
| `test_core_edge_target_unreachable_mid_sync` | 70 s | 1 | 0 s | 81 | 7 s |
| `test_the_item_after_a_failure_and_the_jobs_after_its_job_all_still_land` | 68 s | 1 | 41 s | 46 | 33 s |
| `test_a_non_interactive_run_names_every_item_applies_none_and_mirrors_only_what_it_may` | 60 s | 1 | 23 s | 83 | 61 s |
| `test_dry_run_previews_the_whole_pipeline_and_writes_nothing` | 46 s | 1 | 28 s | 66 | 25 s |
| `test_install_on_target_upgrade_older_version` | 30 s | 1 | 15 s | 16 | 12 s |
| `test_install_on_target_fresh_machine` | 28 s | 1 | 22 s | 17 | 4 s |
| `test_back_sync_clears_warning` | 26 s | 3 | 11 s | 17 | 15 s |

`test_core_edge_target_unreachable_mid_sync` is the outlier of a different kind: 70 s wall for 7 s of remote work. It blocks the pc1→pc2 route and waits out the SSH keepalive timeout (~45 s) plus a 30 s target phase. It is 5.5% of the whole run and nothing is running while it waits.

## What the run does, and how often

Counts are per full run.

| operation | count | total | avg | notes |
|---|---|---|---|---|
| `pc-switcher sync` | 32 | 520 s | 16.2 s | |
| install pc-switcher via `install.sh` | 14 | 103 s | 7.4 s | 7 in fixtures, 7 as the subject of install tests |
| `apt-get install`/`remove` (test setup of divergence) | 18 | 96 s | 5.3 s | |
| other `pc-switcher` CLI calls | 48 | 57 s | 1.2 s | |
| `vm-test-fixtures.sh` (fixture gate) | 12 | 54 s | 4.5 s | 4 per module × 3 modules |
| `pc-switcher self update` | 10 | 50 s | 5.0 s | |
| `snap install`/`remove`/`refresh` | 20 | 36 s | 1.8 s | |
| `apt-get update` | 7 | 25 s | 3.6 s | |
| `flatpak install`/`uninstall` | 9 | 18 s | 2.0 s | |
| `uv tool` install/uninstall | 23 | 12 s | 0.5 s | |
| everything else (queries, asserts, cleanup) | 930 | 204 s | 0.22 s | |

The last row is the quiet one: **930 small commands cost 204 s, 17% of the run**, at ~0.2 s each — one SSH round trip plus a `bash --login` startup per command, not the command's own work.

## Inside a sync

From the subset runs: 9 syncs, 263 s of sync command time, 249 s (95%) attributable to jobs; the remaining 5% is process startup before the first log line and shutdown after the last.

| job | total | share of sync time | avg per sync |
|---|---|---|---|
| `apt_sync` | 83 s | 32% | 13.8 s |
| unattributed (asyncssh's own trace lines) | 79 s | 30% | 11.4 s |
| `flatpak_sync` | 31 s | 12% | 6.2 s |
| orchestrator (connect, locks, gates, config sync, history) | 25 s | 10% | 2.8 s |
| `manual_installs_sync` | 19 s | 7% | 3.7 s |
| `folder_sync` | 8 s | 3% | 2.7 s |
| `snap_sync` | 4 s | 1% | 0.6 s |
| `btrfs_snapshots`, `disk_space_monitor`, `install_on_target`, `dummy_success` | 0 s | 0% | 0 s |

The unattributed 30% sits on asyncssh's connection log lines, which bracket remote command execution — their event text names `apt-get update`, `apt-get install`, `apt-get remove`. Inferred, not separately measured: most of it is target-side apt work, so apt's real share is above 32%.

Slowest individual waits inside those syncs:

| wait | seen | what |
|---|---|---|
| 26.5 s | 2 | `flatpak install … sdl_sopwith` |
| 13.5 s | 5 | `apt-mark showmanual` |
| 9.8 s | 2 | `apt-get --dry-run remove cmatrix` |
| 7.9 s | 1 | `apt-get remove cmatrix` |
| 7.2 s | 2 | `apt-cache policy <every installed package>` |
| 6.7 s | 3 | `apt-cache policy <every installed package>` (manual_installs_sync) |

## Reading this against the ideas already on the table

From `pc216-ideas.md`, with what the numbers say about each:

**Disable sync steps (btrfs snapshots, disk monitor, install_on_target).** Already free. All three measure 0 s inside a sync — btrfs snapshots are near-instant on this filesystem, the monitor only polls, and `install_on_target` is already skipped by `PCSWITCHER_SKIP_INSTALL_ON_TARGET` in the modules that do not test it. Nothing left here. What *is* expensive is `apt_sync` + `flatpak_sync` + `manual_installs_sync` (51% of sync time), and only two modules outside `test_package_sync.py` enable them: `test_end_to_end_sync.py` (by design — it is the full-pipeline test) and `test_dry_run.py`.

**Don't clean up if not needed.** Dead end as stated: teardown is 12 s total, 1% of the run. The cleanup that costs is in *setup* (178 s), and it is dominated by installing pc-switcher (103 s over 14 runs) and the `vm-test-fixtures.sh` gate (54 s over 12 runs), not by state removal.

**Parallel fixtures/setup/teardown.** Partly done — `reset_pcswitcher_state` already gathers its four operations. The remaining serial cost is the per-module install and fixture gate above; whether they can overlap across hosts is untested here (hypothesis, not measured).

**Interleaving jobs/areas into fewer sync runs.** Sync count is 32 for 70 tests, and `test_package_sync.py` already converges several managers per run. The saving from merging is the per-sync fixed cost — orchestrator 2.8 s plus ~1.5 s of startup/shutdown outside the log, so roughly 4 s per sync removed, ~130 s if a third of the syncs could be merged. Real, but smaller than the two items below.

Two costs the ideas list does not yet name, both larger than anything above:

- **Per-command SSH overhead: 204 s (17%)** across 930 small commands, ~0.2 s each of round trip plus login shell, independent of what the command does.
- **One test that only waits: 63 s (5.5%)** of pure idle in `test_core_edge_target_unreachable_mid_sync`, waiting out an SSH keepalive timeout with nothing else running.

## Reproducing

```bash
PCSWITCHER_IT_TIMING=1 PCSWITCHER_IT_TIMING_FILE=/tmp/timing.jsonl ./tests/run-integration-tests.sh
```

Each line is one remote operation: test, phase, kind (`command`, `send_file`, `job`, `gap`), seconds, target, command. `job` and `gap` lines are derived from a sync's own log and are already inside that sync's command time — exclude them before totalling commands.
