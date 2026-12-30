# Package Sync

Package sync replicates *what software is installed* — packages, snaps, flatpaks, and the software none of them can reproduce. Application data belongs to [`folder_sync`](folder-sync.md).

For what package sync is for, read [package-sync-user-requirements.md](../planning/package-sync-user-requirements.md) first. This page tells you what to enable, what pc-switcher will ask you, and what the answers do.

## The seven jobs

Seven independent jobs share one review model. Each has its own enable flag, its own review, and its own failure isolation.

The flag is the config key; the second column is the name the run shows you on screen.

| Flag | Shown as | Covers |
| --- | --- | --- |
| `apt_sync` | Apt packages | Manually-installed apt packages, plus the `/etc/apt` state they depend on: repositories, pins, keys, apt config, holds |
| `snap_sync` | Snaps | Store snaps, converged to the source's exact revision and channel |
| `flatpak_sync` | Flatpaks | Flatpak refs (per user/system scope), the remotes they need, and mask patterns |
| `manual_deb_sync` | Manual debs | apt packages your apt cannot install from any repository |
| `manual_snap_sync` | Sideloaded snaps | Sideloaded snaps installed from a local `.snap` file |
| `manual_flatpak_sync` | Manual flatpaks | Flatpak apps installed from a local bundle or a since-deleted remote |
| `manual_installs_sync` | Manually installed apps | Unowned software under `/usr/local` and `/opt` |

All seven ship **disabled**. Enable them individually:

```yaml
sync_jobs:
  apt_sync: true
  snap_sync: true
  flatpak_sync: true
  manual_deb_sync: true
  manual_snap_sync: true
  manual_flatpak_sync: true
  manual_installs_sync: true
```

Enabling one authorises pc-switcher to install and remove software on the target for that job — hence opt-in per job.

## The three-way ownership split

Three jobs handle software the store or archive can supply: `apt_sync`, `snap_sync`, `flatpak_sync`. Three others handle software of the same shape that no store or archive can supply: `manual_deb_sync`, `manual_snap_sync`, `manual_flatpak_sync`. **The two never overlap.** For every ecosystem, one detection rule assigns each package to exactly one job, and it is applied once per package for the pair of machines rather than once per machine: your source machine's answer decides, except for a package only the target has, which is decided there.

| If you disable | Then software of this kind is synced by nobody |
| --- | --- |
| `manual_deb_sync` | Every apt package apt cannot install from a repository — one installed from a downloaded `.deb`, or one pinned out of every repository that carries it |
| `manual_snap_sync` | Every sideloaded snap |
| `manual_flatpak_sync` | Every flatpak app from a local bundle or since-deleted remote |

Keep the `manual_*` jobs enabled if you have any such software. `apt_sync`/`snap_sync`/`flatpak_sync` will not fill in — they cannot, because a package the store does not offer is not something the store can install.

`manual_installs_sync` is separate: unowned software under `/opt` and `/usr/local` belongs to no other job.

## Job ordering

All seven package jobs **must** be listed before `folder_sync` in your `sync_jobs`. pc-switcher validates this and refuses to start otherwise: software must exist before its data lands on top of it, or the fresh install's stock config overwrites your synced version.

## Batched review

Each enabled job shows you a review before it changes anything. Every screen names the two machines by hostname (`atlas`, `nomad`) — never "source" and "target".

A job's questions come in one order: what arrives, then what moves, then what goes away, then what is only reported. A snippet job asks its two snippet screens first — the items it cannot reproduce yet, then the version differences — and its ordinary install, change and removal screens after them.

Every question is titled `<Verb> <what> on nomad?`, or `from nomad?` where the change takes something off it: `Install apt packages on nomad?`, `Remove sideloaded snaps from nomad?`, `Align snap versions on nomad?`. A one-item screen names the item too — `Install manual deb pcsw-uat-deb on nomad?`. The reported-only groups are the exception: they ask nothing, so they are titled by the condition instead (`Version differences (apt packages)`).

Most items take three answers:

| Key | Answer | Effect |
| --- | --- | --- |
| `y` | Apply (`install`, `remove`, `overwrite`, …) | Make this change on the target |
| `s` | Skip now | Leave it this sync; ask again next sync |
| `x` | Skip for good | Mark it machine-specific; never asked again |

Four questions take **two** answers only (act, or leave it — no record either way):

- Deleting an apt repository or pin file
- Overwriting a repository file both machines have with different content
- Repointing a flatpak remote a machine-specific app depends on

A snap's revision/channel change also takes two answers: nobody keeps a revision as a standing preference per machine. A change that moves the target back to an older revision is on its own screen, `Downgrade snaps on nomad?`.

### Refreshing snaps first

When snaps differ in revision, `snap_sync` first asks whether to refresh them on both machines. Say yes and it runs `snap refresh` on both at the same time, waits, compares again, and asks only about what still differs. Say no and you go straight to the review.

This is the one question that can change software on the source. It covers only snaps both machines have, and leaves out any that are held or marked machine-specific. A refresh that fails (an app still open, for example) is a warning; the review then works with what each machine ended up on. A run with no terminal, a dry run and the `--apply-package-*` flags never refresh.

### Snap refresh settings

snapd's own `refresh.*` settings, including `snap refresh --hold` for all snaps, are copied to the target without a question. With the hold set on both, snaps move only when you refresh or sync. Other snap configuration is not synced: hostname, timezone and network settings belong to the machine, and options of individual snaps, manual connections and aliases are left alone.

**Removal groups start at skip-now.** A bulk confirm can never silently delete something. So do groups that would overwrite an `apt.conf.d` file the target already holds.

An apt package you approve is marked as manually installed on the target, also when it was already there as another package's dependency. `apt autoremove` then keeps it, and the next sync does not offer it again.

Some questions come one-per-screen because they have to show you something first: a file body, a collateral package, an unreproducible item. A question about a file names it, then shows the file, then takes your answer; a file taller than your terminal is printed above the question instead, so none of it is cut off. Every question in the review has a blank line in front of it, whatever came before.

An `apt.conf.d` file being added or deleted is shown whole; one both machines have with different content is shown as a side-by-side diff (target left, source right), or a unified diff on a terminal narrower than 100 columns. A repository conflict shows both copies whole instead: the source's, then the target's, which the answer would overwrite.

Some findings are only reported, not asked about: version differences, origin divergences, repositories the source cannot reproduce. Neither answering nor declining would change anything, so there is nothing to answer.

A question freezes the live display above itself, so you can see where the run is while you answer, and the display comes back a blank line below your answer rather than against it. A job that asks nothing — an empty review, or one holding only reported findings — does not freeze anything: it prints what it found and the display keeps running. With seven package jobs enabled, only the ones that ask leave a frame behind.

## Machine-specific items

Choosing `x` marks the item as belonging to *this specific machine*. The mark is written on the **holding machine** (the one whose copy the answer keeps) and never synced.

Where both machines have the item and their copies differ, a follow-up screen asks whose own version this is — one machine, the other, or both — straight after you answer that item, while its two versions are still on screen above. The keys number the machines as the screen lists them — `1` for the first hostname, `2` for the second, `b` for both — and the column shows the two hostnames. Naming both records one on each, so the answer survives either machine losing its copy.

It is the one screen that starts on no answer at all. `<enter>` does nothing until its row has a key, and says so — neither machine is the holder by right, and the record it writes is permanent.

The mark lasts as long as the software is on the holding machine. Once it is gone, the mark is dropped and the run says so.

Marks live under `~/.config/pc-switcher/<manager>.decisions.yaml`. To un-mark, delete the entry (or the whole file).

## Install snippets for unreproducible items

The four `manual_*` jobs share one snippet registry at `~/.config/pc-switcher/package-snippets.yaml`. When one of these jobs finds an item, you have three choices:

- `y` — Write an install snippet. One editor opens for the install-or-update body; `manual_installs_sync` opens a second for an installed-version body. Each editor's prompt says what to type; when it closes, the body you wrote stays in the scrollback under a title naming which snippet it is.
- `s` — Skip now.
- `x` — Never install here.

The **installed-version snippet** belongs to `manual_installs_sync` alone: nothing else can say which version of an unowned path is installed, while the other three jobs ask `dpkg-query`, `snap list` and `flatpak list`. It runs on both machines every sync to detect drift, and must be read-only — pc-switcher cannot check that. Example: `/opt/foo/bin/foo --version`.

The **install-or-update snippet** runs on the target to install or update. Runs as the target user with no wrapping sudo — put `sudo` inside the snippet if you need it. Example:

```bash
sudo DEBIAN_FRONTEND=noninteractive dpkg --install /path/to/package.deb || \
sudo DEBIAN_FRONTEND=noninteractive apt-get install --assume-yes --fix-broken
```

Every body an entry takes is stored verbatim and mandatory. An empty body is refused. What you write is printed back under the editor, full width, so the scrollback keeps the record of it.

Where both machines have an item at different versions you are asked about that item on its own, with the recorded install snippet printed above the answers: `y` replays it, `w` rewrites it first and then replays it, `s` leaves the target's version alone this run.

Convergence means the target reading back the source's version, not the snippet exiting zero. Where a replay leaves the version unchanged, you are asked again — this time to write a new snippet or leave it for this run, again with the body that did not work printed above. There is no purge-and-retry option: if your installer will not overwrite, `rm -rf … &&` goes into your own new snippet.

The registry syncs between machines with each snippet job's push. A transfer that would lose or change an entry the target holds asks you to confirm; declining aborts the run so you can consolidate the two registries by hand.

### When apt can install a package you have a snippet for

apt is the one ecosystem where your snippet and the package manager can both account for the same package, and nothing on either machine says which of you installed it. When the registry has a snippet for an apt package your source machine has installed **and** apt there can install that name from a repository, `manual_deb_sync` shows you the snippet, the repository apt would install from, and two answers:

- `y` — apt installed it. The snippet is deleted from both machines' registries, and the package is apt's from then on.
- `k` — you installed it. The snippet stays.

Nothing is recorded either way, so you are asked again on every sync while the state lasts. To end it, make apt stop offering the package — write `/etc/apt/preferences.d/keep-<package>` on the source machine:

```plain
Package: <package>
Pin: release *
Pin-Priority: -1
```

apt then reports `Candidate: (none)` for it, pc-switcher reads the package as yours, and the question stops. The negative pin also makes the repository copy ineligible for an explicit `apt install`; `apt-mark hold` is weaker — it defers apt's automatic action only, and an explicit `apt install` overrides it. Neither takes the repository rows out of `apt-cache policy`'s version table, and either way that package's security updates become yours to apply.

snap and flatpak never ask this: a sideloaded snap's `x`-prefixed revision and a flatpak app's recorded remote already say how the software got there.

## Ubuntu Pro and ESM

If your source uses Ubuntu Pro's ESM repositories and your target is not attached, `apt_sync` asks before writing anything. Two answers: attach the target (pc-switcher gives you the `sudo pro attach <token>` and `sudo pro enable esm-apps esm-infra` commands to run there, plus a link to [Ubuntu's tutorial](https://documentation.ubuntu.com/pro/attach-tutorial/)) or skip Apt packages for this run. Every other job still runs.

Skipping costs the whole apt job, not just the two ESM files: pins always-sync, so the source's ESM pins would reach a target without the sources they name, leaving a candidate selection matching neither machine.

A non-interactive run takes the skip. pc-switcher cannot attach the target on your behalf.

## Prerequisites

Each enabled job needs passwordless sudo where it writes:

| Job | Source | Target |
| --- | --- | --- |
| `apt_sync` | required | required |
| `snap_sync` | required (`/usr/bin/snap`) | required |
| `flatpak_sync` | none | required only when a system-scope item is in play on either machine |
| `manual_deb_sync` | none | none |
| `manual_snap_sync` | none | none |
| `manual_flatpak_sync` | none | none |
| `manual_installs_sync` | required (`/usr/bin/find`, `/usr/bin/test`) | required (`/usr/bin/find`, `/usr/bin/test`) |

The other `manual_*` jobs pre-validate no sudo: their detection reads unprivileged. `manual_installs_sync` reads `/opt` and `/usr/local` with `sudo find` and `sudo test`, since an install script may leave a root-only directory there. An approved removal on any of the first three needs root on the target and fails as its own item if that is not available. Snippet privilege is the author's — put `sudo` inside the snippet if needed.

`apt_sync` refuses to start while apt cannot fetch and verify every repository configured on either machine — a vendor that rotated its signing key is the usual cause. Your own `apt-get update` only warns about that and keeps the old index, but on a machine that never had the repository it is an error that blocks every install. pc-switcher checks with a throwaway `apt-get update` that leaves your package lists alone, quotes apt's errors, and tells you to fix or remove the repository and confirm with `sudo apt-get update`.

A run also pauses each machine's automatic updaters for the sync window and restores them afterwards (the target gets the source's snap hold, if `snap_sync` is enabled), so nothing moves package state under a job mid-convergence. Each pause is held only where a job that is enabled needs it: snapd's auto-refresh for `snap_sync` and `folder_sync`, the apt update timers for `apt_sync`, `manual_deb_sync` and `manual_installs_sync`. The pauses expire on their own if the run dies.

The pauses are pc-switcher's own commands, on both machines, so they need passwordless sudo on both — `/usr/bin/snap` for the snapd pause, `/usr/bin/systemctl` and `/usr/bin/systemd-run` for the apt one. Whichever of them your enabled jobs ask for is checked before the run starts, and a machine that cannot run them refuses the sync with the sudoers line to add. That is why a run of nothing but `manual_deb_sync` still asks both machines for sudo, though the job itself needs none.

## Auditing every command

`pc-switcher sync <hostname> --confirm-each-command` inserts one prompt before every operation that changes state on either machine — package installs, `/etc/apt` writes, snippet replays, decision-file writes, the snap refresh pause, the sync-history update. Read-only commands stay silent (a read under `sudo` is still a read).

Each prompt shows the command verbatim, the job, and the hostname. Answer `p` to proceed or `a` to abort the whole sync. There is no per-command skip: one reviewed item can span several commands.

The flag needs a real terminal and is meant for auditing runs you do not trust yet, not for everyday syncs.

## Converging unattended

Two flags answer a package review in advance so a run with nobody watching can still converge:

- `--apply-package-installs` — everything that ADDS software (installs, adds, enables, converges an item to the source's content)
- `--apply-package-removals` — everything that TAKES software AWAY (removes, deletes, disables, deletes repositories and pins, loses a protected package)

Pass both to replicate the source's whole state. Pass one to converge that direction only.

Four things neither flag answers, because none of them can be settled from the source's package list:

- A repository conflict where a machine-specific package depends on the file
- An `apt.conf.d` file the target already holds
- An unreproducible item (writing a snippet needs an editor)
- The Ubuntu Pro attachment question

Each is left as a run with nobody to ask leaves it: named, and skipped for this run.

A registry transfer that would lose an entry is the one exception — it still ends the run so you can consolidate by hand.

Neither flag records a machine-specific mark, and neither writes a snippet.

`--yes` is unrelated (it belongs to `config_sync`) and answers no package review.

## When something goes wrong

Every approved item is attempted. Failures are collected and reported together, each naming its item, once. One failed item does not block the rest of its job; one failed job does not stop the others.

A snippet the other machine refuses is the one failure you are asked about rather than told about. The body you wrote is shown under a title saying it failed there, with what the machine said beside it, and the item's own question comes again: correct the snippet and it is replayed, or skip it and the entry is dropped so the next sync asks you to write it afresh. A skipped item is neither applied nor failed, so the job still reports success. With nobody at the terminal one attempt is made and the item is left alone with a warning. A snippet that disappeared between the review and the replay has nothing to correct and fails as its own item.

A read that does not answer — snapd unreachable, apt lock held on the source, a network drop — fails the job once, naming the command and the tool's own stderr. It never proposes removing everything on the other machine because one read returned nothing.

## What the log keeps

The log is where you reconstruct why, months later:

- Every reviewed item with the decision it got, skipped items included
- Every applied change, one line per item (act, item, manager, machine)
- Every self-directed change by a package manager (dependencies apt resolves for itself)
- At `log.file: DEBUG`, every command's output verbatim

One class of content is withheld everywhere: a credential embedded in a URL is redacted in logs, prompts, review lines, file bodies shown for decisions, and snippet bodies shown for the registry-consent question. What is stored and replayed stays exactly as written.
