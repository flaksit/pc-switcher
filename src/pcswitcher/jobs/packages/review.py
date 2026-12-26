"""Batched review — the single interaction surface for every package diff (`PKG-FR-BATCHED`).

Each package job computes its own set of differences against the source's manifest and hands
them to `review_items` as `ReviewGroup`s before applying anything. The user answers one
screen per group in one sitting rather than a sequence of yes/no prompts.

An actionable group is one `decision_list` screen (`packages.decision_list`): every item on
its own row, the decision it currently carries in a column to the right, one key per answer.
Nothing is echoed afterwards — the answered list stays in the scrollback, and the decision
column is the record. That also removes the Rich panel that used to precede each screen:
the control lists the items itself, so a panel above it said everything twice. The panel
survives where there is nothing to answer: a report group, and the whole non-interactive
path (`PKG-FR-NO-TERMINAL`), where it IS the report.

This composes with the single persistent Live display exactly
as `TerminalUIConfirmer.confirm` (`pcswitcher.confirmer`) does: pause the live region before
the prompt, run the blocking prompt off the event loop via `asyncio.to_thread` (ADR-005 —
no blocking calls on the event loop), and resume it in a `finally` so the terminal is always
handed back even if the prompt raises.

Removals get their own group, never sharing a screen with installs (`PKG-FR-SKIP-ONCE`/`PKG-FR-BATCHED`): a bulk
confirm that also deleted software would be exactly the silent-destruction failure `PKG-FR-SKIP-ONCE`
exists to prevent, which is also why a removal-direction row starts at skip-once while an
install-direction row starts applied. A group whose change replaces content the target's
own user wrote starts at skip-once too (`ReviewGroup.overwrites_authored_content`). Which
of a caller's `ReviewGroup`s are "removal-direction" is decided by `ReviewGroup.action`;
grouping itself (turning an `ItemDiff` into `ReviewGroup`s keyed by manager+action) belongs
to `PackageSyncJob._build_review_groups`, and this module only consumes already-grouped
input.

`ask_gate` is the one question here that is NOT a review item: a two-answer yes/no about the
target's environment, asked before any group is built, whose "no" answer means there is no
review to hold (`apt_sync`'s Ubuntu Pro gate, `PKG-FR-DISTRO-FILES`). It lives here because this
module already owns pause-the-live-UI-ask-resume, interactivity detection and the
Ctrl-C-aborts-the-sync rule; it returns `None` when nobody could be asked, and the caller
owns what that means.

`PKG-FR-SKIP-ONCE`'s three answers are all on the one screen for an actionable group (install / change /
remove direction): apply, skip now, or skip for good —
treat the item as specific to one machine, which makes it inert here in both roles (`PKG-FR-MACHINE-SPECIFIC`).
Those are the decisions; what each screen CALLS them is `_options_for` and the hints beside
them, which say the act, the machine it happens to, and how long the answer lasts.

One follow-up question comes per item, immediately after the answer that raises it: an item
BOTH machines have with different content has no holding machine the run's own direction can
name, so "keep for good" on one of those leaves open whose copy the answer is about
(`PKG-FR-MARK-SIDE`). Each such item gets its own further screen — one row, three answers
naming the two machines and both — and the chosen `MarkSide` comes back in
`ReviewOutcome.mark_sides` for `PackageSyncJob._record_permanent_skips` to write on. It goes
directly under the item's own screen because that is where the two versions it has to be
read off are; collected into one screen at the end it arrived once every one of them had
scrolled away. It is a follow-up rather than a fourth answer on the item's screen because
the question only exists where the answer was permanent. A run that reaches no such answer
never sees it, and a run with nobody to ask never gets that far. It is also the one screen
that starts on no answer at all and refuses `<enter>` until its row has one: neither machine
is the holder by right, so there is nothing harmless to default to.
A `REPORT_ONLY` group is not answerable at all: nothing converges either way and no machine
holds an informational item, so `_print_report_group` prints it and the review moves on.

`PACKAGE_REVIEW_AUTOMATION_ENV`: undocumented escape hatch for integration tests, which run
without a TTY and cannot drive a real terminal prompt. When set, its value is trusted JSON
(no schema validation) mapping item_id -> decision, applied instead of prompting. It never
widens what the review offers (items are still exactly what the caller passed in) and
is deliberately absent from `--help` and the config schema (`PKG-FR-NO-TERMINAL`, `PKG-NG-AUTOMATION-ENV`), so
nothing offers it as a way of running the tool. It is named in the docs as an accepted cost,
because its answers count as the user's own: a permanent one writes a machine-specific mark.

A `ReviewGroup` whose `action` is `UNREPRODUCIBLE_REVIEW_ACTION` gets a different
interaction shape from every other group (`PKG-FR-MANUAL-RESOLUTION`): instead of a row on a decision screen, each
entry is resolved one at a time with a three-way choice — write the commands that install
it, mark it as belonging to the source machine alone, or skip for now — because "should this
apply" is not the question for an item no package manager can reproduce; "how does the other
machine get this" is.
The two screens that replay a snippet already on record — the version difference and the
retry after one that moved no version — print that install body above their answers, the way
a deletion screen prints a pin file whole: "is the recorded snippet still right" is the
question, and it cannot be answered from the item's name. A body the user WRITES is printed
too, under the editor and full width, so the scrollback keeps what was authored.
`ReviewOutcome.snippets` carries that group's authored snippets back to the caller
(`PackageSyncJob.apply()`), which persists them. An interactive review always resolves
every entry (decision 10): an empty snippet capture re-prompts rather than falling through
to an "unresolved" state, and Ctrl-C anywhere in the review aborts the whole sync
(`SyncAbortedByUser`) rather than skipping items. `ReviewOutcome.unresolved` is therefore
populated only on the non-interactive path, where it reports (never fails) the items no
one was present to resolve (`PKG-FR-NO-TERMINAL`).

A `ReviewGroup` whose `action` is `REPO_REMOVAL_REVIEW_ACTION` uses the same screen with one
fewer answer (`PKG-FR-SKIP-ONCE`): delete, or leave it for now. It starts at skip-once like every
other removal direction and is never offered permanence, so `Decision.SKIP_ALWAYS` is
unreachable for it and nothing about it is ever recorded. That is why `_REMOVAL_ACTIONS` and
`_PROMOTABLE_ACTIONS` are two independent sets rather than one derived from the other. An
entry carrying `ReviewEntry.content` shows that whole file on its question screen: a pin
file's name says nothing about what it does, and its name is all a decision row can show.

The groups whose question is about files — that deletion, `REPO_CONFLICT_REVIEW_ACTION`, and
any other whose entries carry `ReviewEntry.versions` or `ReviewEntry.content` — are resolved
one entry at a time by `_review_file_group`, the file shown inside the question screen between
the question naming it and the answers. `REPO_CONFLICT_REVIEW_ACTION` (`PKG-FR-REPO-CONFLICT`)
is the two-answer one: something that differs on the two machines and feeds an item the target
recorded machine-specific — a repository file for `apt_sync`, a remote for `flatpak_sync` —
shown as both whole versions, the source's first since that is the copy the screen proposes,
and never a unified diff. It is answered overwrite or skip-once, recorded neither way, starting
at skip-once because an overwrite moves software the target explicitly marked
machine-specific. The ordinary groups for `/etc/apt/apt.conf.d` (`PKG-FR-APTCONF`) keep their
three answers: an added or deleted file is shown whole and a changed one as a side-by-side diff
(`_print_file_change`), because a filename and two digests are nothing anyone can decide from.

A `ReviewGroup` whose `action` is `SNAP_CHANGE_REVIEW_ACTION` (defined in `sync_core`, where
the snap job builds it) is the ordinary decision screen with the third answer missing: it is
in neither `_REMOVAL_ACTIONS` — converging a snap onto the source's revision or channel
overwrites nothing the user authored, so the row starts applied — nor `_PROMOTABLE_ACTIONS`,
because a revision is not a standing per-machine preference and recording one leaves the two
machines' records disagreeing about a snap neither would raise again
(`PKG-FR-NO-MARK-ON-SNAP-REVISION`). Apply or skip-once, and nothing recorded either way.

A `ReviewGroup` whose `action` is `COLLATERAL_REVIEW_ACTION` likewise gets its own
interaction shape (`PKG-FR-COLLATERAL-MANUAL`): each entry is a package the TARGET protects — its own apt has it
marked manually installed, or that machine marked it machine-specific — that the pending
transaction would remove, downgrade or upgrade, resolved one at a time with a three-way
choice — apply, keep the package, or stop the whole sync. The decision
is recorded against the entry's `item_id` (the triggering change, set by the caller), so
"apply" proceeds with it, "keep" leaves it unapproved, and "stop" raises
`SyncAbortedByUser` naming the collateral package. A non-interactive run leaves every
collateral entry `SKIP_ONCE` like every other item, so the change it gates is simply not
approved (`PKG-FR-NO-TERMINAL`).

Every screen here names the two machines by hostname. `review_items` takes both and they
are required: what an answer costs is "nomad loses this package", never "the target loses
this package", and no wording in this module may fall back to the tool's own vocabulary for
the user's computers. Source and target survive as the names of the ROLES in code,
docstrings and logs, which is where they belong.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from io import StringIO
from itertools import zip_longest
from typing import Any, Protocol, runtime_checkable

import questionary
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.styles import Style
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from pcswitcher.jobs.packages import prompt_navigation
from pcswitcher.jobs.packages.decision_list import UNANSWERED, DecisionOption, DecisionRow, decision_list
from pcswitcher.jobs.packages.items import carries_version_body
from pcswitcher.jobs.packages.state import SnippetBodies, VersionedSnippetBodies
from pcswitcher.models import SyncAbortedByUser
from pcswitcher.redaction import redact_credentials
from pcswitcher.terminal import is_interactive

__all__ = [
    "COLLATERAL_REVIEW_ACTION",
    "PACKAGE_REVIEW_AUTOMATION_ENV",
    "REPO_CONFLICT_REVIEW_ACTION",
    "REPO_REMOVAL_REVIEW_ACTION",
    "SNIPPET_OWNERSHIP_REVIEW_ACTION",
    "UNREPRODUCIBLE_FAILED_REVIEW_ACTION",
    "UNREPRODUCIBLE_RETRY_REVIEW_ACTION",
    "UNREPRODUCIBLE_REVIEW_ACTION",
    "UNREPRODUCIBLE_UPDATE_REVIEW_ACTION",
    "Decision",
    "MarkSide",
    "ReviewEntry",
    "ReviewGroup",
    "ReviewOutcome",
    "ReviewPolicy",
    "Reviewer",
    "TerminalUIReviewer",
    "ask_gate",
    "asks_for_a_decision",
    "policy_answers_any",
    "review_items",
]

_logger = logging.getLogger("pcswitcher.jobs.packages.review")

# Undocumented on purpose (`PKG-FR-NO-TERMINAL`): lets integration tests answer a review without a TTY.
# Never mentioned in --help, the config schema, or docs/configuration.md.
PACKAGE_REVIEW_AUTOMATION_ENV = "PCSWITCHER_PACKAGE_REVIEW_AUTOMATION"

# Sentinel `ReviewGroup.action` a caller (today, only `AptSyncJob`) uses to mark a group of
# `/etc/apt` repository or pin DELETIONS as taking only two answers — delete, or leave it
# for now (`PKG-FR-SKIP-ONCE`). Unlike the other two sentinels this needs no
# per-entry flow: it renders as an ordinary decision screen starting at skip-once, and the
# whole difference is that the third answer is absent from it. A permanent machine-local
# mark on a file whose entire purpose is to feed packages would silently and permanently
# change where those packages come from, and the user's remedy is consolidating the two
# machines' files, not recording a preference. One sentinel, two groups: `_build_review_
# groups` keys on (action, item_class), so repositories and pins still reach the user as
# separate screens with separate titles.
REPO_REMOVAL_REVIEW_ACTION = "repo_removal"

# Canonical removal-direction action values (`PKG-FR-SKIP-ONCE`'s "remove/delete/disable" family). Any
# `ReviewGroup.action` outside this set is treated as install-direction (starting applied)
# — covers "install"/"add"/"enable" as well as "change" (converging an existing item to
# match the source is not the destructive branch a bulk confirm must guard against).
_REMOVAL_ACTIONS = frozenset({"remove", "delete", "disable", REPO_REMOVAL_REVIEW_ACTION})

# `ReviewGroup.action` values whose items carry a converge verb AND may be recorded
# machine-specific, and are therefore the only ones whose screen offers the third answer
# (`PKG-FR-SKIP-ONCE`).
#
# Enumerated independently of `_REMOVAL_ACTIONS` rather than derived from it: "starts at
# skip-once" and "is offered permanence" are two different questions about a group, and
# `PKG-FR-SKIP-ONCE`'s two-answer screens answer them differently — `REPO_REMOVAL_REVIEW_ACTION`
# is in the first set and deliberately absent from this one.
_PROMOTABLE_ACTIONS = frozenset({"install", "add", "enable", "change", "remove", "delete", "disable"})

# An item the two machines both have at different versions is neither arriving nor leaving,
# so its permanent answer names a different holder from an install's (`_hints`). A reported
# condition is not answered at all, and `review_items` routes it away before any screen is
# built. Spelled as the `DiffAction` values rather than imported: `sync_core` imports this
# module, not the other way round.
_CHANGE_ACTION = "change"
_REPORT_ACTION = "report_only"

# The version (or scope, or arch) an item label carries after its name: `tree (2.1.1)`,
# `sopwith/x86_64/stable (2.9.0, flathub, user)`. Anchored at the end and forbidding nested
# parentheses so a name that merely CONTAINS one keeps it.
_TRAILING_PARENTHETICAL = re.compile(r"\s*\([^()]*\)$")

# Sentinel `ReviewGroup.action` a caller (today, only `AptSyncJob`) uses to mark a group
# of unreproducible items (`PKG-FR-MANUAL-SCOPE`/`PKG-FR-MANUAL-RESOLUTION`) as needing the three-way per-entry
# resolution flow
# below, rather than an ordinary decision screen. Not a `DiffAction` value — this is a
# `packages.review`-owned interaction kind, independent of the underlying diff's own
# `action` (which stays `REPORT_ONLY`/`INSTALL` per the diff-class taxonomy).
UNREPRODUCIBLE_REVIEW_ACTION = "unreproducible"

# The same per-entry flow for an item BOTH machines have at different versions, where the
# source's registry already holds a body (`PKG-FR-VERSION-SNIPPET`). Its act replays that body; its second
# answer replaces it first, because a version that will not move is usually a body that no
# longer installs what its author meant. There is no permanent answer: convergence and
# skip-for-this-run are the only two ways the loop behind it ends, and "never update this"
# is a standing preference about a version, which `PKG-FR-NO-MARK-ON-SNAP-REVISION` already
# rules out one ecosystem over.
UNREPRODUCIBLE_UPDATE_REVIEW_ACTION = "unreproducible_update"

# The narrowed menu the converge loop puts after a replay that changed no version
# (`PKG-FR-MANUAL-CONVERGE-LOOP`, `PKG-FR-ASK-AGAIN`): write a new body, or stop. The act
# is gone because it has just been carried out and did nothing — running the same bytes
# again is the same no-op, and offering it would invite a loop the user cannot win.
UNREPRODUCIBLE_RETRY_REVIEW_ACTION = "unreproducible_retry"

# The menu the converge loop puts after a replay that EXITED NON-ZERO
# (`PKG-FR-MANUAL-FAIL-ITEM`): the item's own question again, with its three answers
# reworded for a body that has already run and failed. Distinct from the retry sentinel
# above because the two describe different facts — a body that ran and moved nothing is not
# a body the target refused — and because this one keeps the permanent answer: the failure
# is as good a moment as any to decide the software is the source's own.
UNREPRODUCIBLE_FAILED_REVIEW_ACTION = "unreproducible_failed"

# The actions whose answer is an authored shell body rather than a decision. Together
# they are what `policy_decision` refuses to answer from the command line and what a run
# with no terminal reports as unresolved — an editor is not something a flag can drive.
_AUTHORING_ACTIONS = frozenset(
    {UNREPRODUCIBLE_REVIEW_ACTION, UNREPRODUCIBLE_RETRY_REVIEW_ACTION, UNREPRODUCIBLE_FAILED_REVIEW_ACTION}
)

# Sentinel `ReviewGroup.action` a caller (today, only `AptSyncJob`) uses to mark a group
# of manual-collateral items (`PKG-FR-COLLATERAL-MANUAL`) as needing the three-way per-entry resolution flow
# below — apply / keep the package / stop the sync — rather than an ordinary decision
# screen. A manual-collateral item is a package `Collateral.protected` covers that the
# pending transaction would remove, downgrade or upgrade; whether to lose it is not
# a question the decision screen expresses, so it gets its own prompt (sibling to
# `UNREPRODUCIBLE_REVIEW_ACTION`). Apply records `Decision.APPLY` against
# `ReviewEntry.item_id`, keep records `Decision.SKIP_ONCE`, and stop raises
# `SyncAbortedByUser` naming the collateral package. The caller maps that recorded decision
# onto the changes that cause it (`AptSyncJob.accept_review`): APPLY lets them proceed and
# allows the collateral removal, SKIP_ONCE leaves exactly those unapproved.
COLLATERAL_REVIEW_ACTION = "collateral"

# Sentinel `ReviewGroup.action` for the one `/etc/apt` CHANGE that is still a question
# (`PKG-FR-REPO-CONFLICT`): a repository file present on both machines with different content that
# feeds a package the target recorded machine-specific. Every other change overwrites
# silently, because the user asked for the two machines to match; this one cannot, because
# overwriting it moves software the user explicitly told this tool to leave alone.
#
# A two-answer decision screen preceded by each entry's two versions: overwrite records
# `Decision.APPLY`, skip records `Decision.SKIP_ONCE`, and there is no third answer — the
# remedy is consolidating the two files, not recording a preference. `ReviewEntry.versions`
# carries both file contents, printed as two panels rather than a unified diff.
REPO_CONFLICT_REVIEW_ACTION = "repo_conflict"

# Sentinel `ReviewGroup.action` for the one question the registry itself raises
# (`PKG-FR-DEB-AMBIGUITY`): a snippet is on record for an apt package the source's own apt
# can install from a repository. Either the user installed it by hand and apt happens to
# carry the name too, or it is an ordinary apt package with a snippet left over — and
# nothing on either machine tells the two apart, so the user does.
#
# Its own sentinel rather than an ordinary screen because it decides nothing about software:
# no diff exists for it, no converge follows it, and neither answer may be recorded anywhere
# (which is what makes the question come back while the state does). One item per screen, so
# the recorded snippet can be printed above the question that is about it.
SNIPPET_OWNERSHIP_REVIEW_ACTION = "snippet_ownership"


class PausableUI(Protocol):
    """The subset of `TerminalUI` the review needs to pause/resume the live display."""

    def pause(self) -> None: ...

    def resume(self) -> None: ...


@contextmanager
def _display_handed_over(ui: PausableUI, *, for_a_question: bool) -> Generator[None]:
    """Hand the live display over for the blocking prompts inside, and take it back however
    the block ends — only where a question is actually going to be put.

    `ui.pause` stops the Live non-transiently on purpose, so its last frame (status line,
    every progress bar, the whole Recent Logs panel) stays in the scrollback as the context
    the question is answered in. That frame is worth one repeat of the run's own display
    per question, and nothing at all for a step that asks none: seven package jobs and one
    question between them left seven frames (#279).

    A body that only PRINTS needs no handover. Rich places console output above a running
    Live's region and leaves it in the scrollback, which is where a report belongs when
    nothing blocks on input.
    """
    if not for_a_question:
        yield
        return
    ui.pause()
    try:
        yield
    finally:
        ui.resume()


async def _ask(prompt: questionary.Question, *, console: Console) -> Any:
    """Put one question and return whatever its widget answers.

    Every question in this module goes through here, which is what makes the blank line in
    FRONT of a question a property of asking rather than of each screen remembering to print
    one (#287). It used to come from a bare `console.print()` at whichever sites happened to
    have one, so two questions of the same job ran together — the install editor and the
    version editor for one item, printed with nothing between them.

    Nothing else in this module prints a bare blank line before a question, so the
    separation cannot double: a screen's own heading owns the blank in front of ITSELF, and
    the evidence between that heading and the question keeps the two apart.

    The blocking widget runs off the event loop (ADR-005) exactly as it did at each site.
    `Any` because that is what `questionary.Question.ask` returns and what the four widget
    kinds here disagree about; every caller annotates its own result.
    """
    console.print()
    return await asyncio.to_thread(prompt.ask)


@dataclass(frozen=True)
class ReviewEntry:
    """One item awaiting a decision inside a `ReviewGroup`.

    Deliberately minimal — this module has no dependency on the real item model plan
    02-03 introduces. Plan 02-05 adapts `ItemDiff` onto this shape.

    `versions` carries `(the target's current content, the source's content)` of a file both
    machines have with different content. `content` is the one-block counterpart, for a file
    only one machine has: there is no second version to compare it against, and a filename
    alone is not something anyone can decide from. How each is drawn is the screen's business
    (`_print_file_evidence`).

    `answer_hints` is `(act, skip now)` for the screens that ask about one item at a time,
    where the sentences beside the keys name THIS item's own change — "remove fortunes-min
    from nomad, so fortunes is removed as well" is not something a screen-wide hint can say,
    and the same screen's next item may be a downgrade rather than a removal. Only the
    caller knows the change that causes the item, so only the caller can phrase it.

    Every string here is redacted at construction (`PKG-FR-CREDENTIAL-PRIVACY`, ADR-021):
    this is the shape every review line is built from, and the only one carrying the whole
    file bodies a question prints — a repository file, a remote's fields, a pin file — each
    of which can hold `https://user:token@host/` inside it. `item_id` is left alone: it keys
    a recorded decision across runs, so rewriting it would make that decision unfindable.
    """

    item_id: str
    label: str
    action_label: str
    detail: str | None = None
    versions: tuple[str, str] | None = None
    content: str | None = None
    answer_hints: tuple[str, str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "label", redact_credentials(self.label))
        if self.detail is not None:
            object.__setattr__(self, "detail", redact_credentials(self.detail))
        if self.versions is not None:
            object.__setattr__(self, "versions", tuple(redact_credentials(body) for body in self.versions))
        if self.content is not None:
            object.__setattr__(self, "content", redact_credentials(self.content))
        if self.answer_hints is not None:
            object.__setattr__(self, "answer_hints", tuple(redact_credentials(hint) for hint in self.answer_hints))


# The verbs that take software OFF a machine. Their titles read "from {target}"; every
# other verb puts something there and reads "on {target}".
_TAKES_FROM: frozenset[str] = frozenset({"remove", "delete"})


def change_title(verb: str, noun: str, target: str) -> str:
    """`{Verb} {noun} on|from {target}?` — the shape every title that asks about a change
    takes, group and single item alike (`PKG-FR-NAME-THE-MACHINES`).

    One builder rather than an f-string per site because the rule the sites kept getting
    wrong is which machine a title names: some named the source, some named nobody, and a
    user reading a screenful of them cannot tell which of those means "on this machine".
    A per-item title passes `f"{singular noun} {label}"` as the noun.

    Report-only groups do not come through here: they announce a condition rather than ask
    about a change, so they take no machine and no question mark. That is the rule for every
    title in the package review, wherever it is built — a title asking the user to decide
    about a change ends in `?` (here), and so does a genuine wh-question ("Who put X on
    atlas?"); a title stating a finding or a condition does not, however question-shaped the
    sentence looks.
    """
    return f"{verb.capitalize()} {noun} {'from' if verb in _TAKES_FROM else 'on'} {target}?"


def version_mismatch_title(label: str, source: str, target: str) -> str:
    """The per-item title for one thing both machines have at different versions.

    Names both machines rather than the target alone: which version wins is the whole
    question, and "pc2 has a different version" left the user to work out what it would be
    changed to.

    No noun: the heading above the recorded snippet names what the item is, and a title
    repeating it said the same word twice on one screen.
    """
    return f"{source} and {target} have different versions of {label} — update it on {target}?"


@dataclass(frozen=True)
class ReviewGroup:
    """One screen's worth of same-manager, same-direction entries.

    `action` is shaped like the `DiffAction` enum a future plan introduces (e.g.
    "install"/"remove"/"change") but stays a plain string here so this module carries no
    dependency on that type yet. `title` must name the concrete verb for the item class
    ("Remove packages", not "Apply") — the caller building the group owns that wording.

    `note` is a line printed under a group that is reported rather than asked about: what
    to do about the condition, when the answer is not a decision on this screen.

    `overwrites_authored_content` starts this group's rows at skip-once even though its
    action is not a removal (`PKG-FR-HARMLESS-DEFAULT`): an `/etc/apt/apt.conf.d` file the
    target already holds is content the user wrote there, and replacing it unread is as
    irreversible as a deletion. A snap the run moves to another revision or channel is not —
    converging software the user asked for overwrites nothing they authored — so the caller
    decides this per group rather than every CHANGE starting skipped.

    `recorded_bodies` is what the snippet registry already holds for these entries, so an
    answer that rewrites a snippet opens its editors on that content instead of on nothing
    (`PKG-FR-VERSION-SNIPPET`). Only the two groups whose items HAVE a recorded snippet supply it; this module
    never reads a registry itself, exactly as it never reads a repository file.

    `evidence_title` heads the recorded-snippet block, for the two screens the converge loop
    puts after that body has already RUN: what it did is the fact the answer turns on, and
    only the caller knows it. Absent everywhere else, where the block keeps its
    forward-looking default (`_print_recorded_snippet`).

    `item_noun` is the SINGULAR word for one of these entries ("manual deb"), carried only
    by the groups this module titles per item — the whole-group screens are titled once, by
    the caller. It travels on the group because the noun belongs to the job and the sentence
    belongs here.
    """

    manager: str
    action: str
    title: str
    entries: Sequence[ReviewEntry]
    note: str | None = None
    overwrites_authored_content: bool = False
    recorded_bodies: Mapping[str, SnippetBodies] | None = None
    evidence_title: str | None = None
    item_noun: str = ""


class Decision(StrEnum):
    """The three-way outcome `PKG-FR-SKIP-ONCE` requires for every reviewed item."""

    APPLY = "apply"
    SKIP_ONCE = "skip_once"
    # "Treat this item as specific to this machine": it goes inert here in BOTH roles
    # (`PKG-FR-MACHINE-SPECIFIC`), so it is neither pushed from here nor converged onto here. The sentence the
    # user reads beside this answer says the consequence — they will not be asked again
    # (`PKG-FR-EFFECT-NOT-MECHANISM`) — because "pc-switcher stops touching the item" is
    # the machinery, and what it costs to choose permanence is what a permanent answer has
    # to be chosen on.
    SKIP_ALWAYS = "skip_always"


class MarkSide(StrEnum):
    """Which machine's own copy a `SKIP_ALWAYS` on a CONFLICTING item is about.

    A conflicting item is one both machines have with different content, and it is the one
    case where the run's own direction cannot name the holding machine: either copy can be
    the one the user means to keep, and the machine that recorded the mark takes the other
    role as soon as the next sync is launched from the other end (`PKG-FR-MACHINE-SPECIFIC`). So the user says
    which, and `BOTH` is a real answer rather than a hedge — it records on each machine, so
    the answer survives either machine losing its copy (`PKG-FR-MARK-LIFETIME`).

    Nothing else takes one: an install is on the source alone and a removal on the target
    alone, so for those the action already names the holder.
    """

    SOURCE = "source"
    TARGET = "target"
    BOTH = "both"


@dataclass(frozen=True)
class ReviewOutcome:
    """The result of a review: every entry's decision, plus how it was reached.

    `snippets` (item_id -> the bodies its kind takes,
    `PKG-FR-SNIPPET-VERBATIM`/`PKG-FR-VERSION-SNIPPET`) is populated by any of the three
    per-entry snippet groups' resolutions. `unresolved` (item ids, `PKG-FR-MANUAL-RESOLUTION`) is populated ONLY on a
    non-interactive run, listing the unreproducible items no one was present to resolve
    (`PKG-FR-NO-TERMINAL` reporting); an interactive review always resolves every entry (decision 10), so
    it leaves `unresolved` empty. Every other group leaves both at their empty defaults, so
    callers constructing a `ReviewOutcome` by hand (tests, and `PackageSyncJob.apply()`'s
    decision handling) are unaffected.

    `mark_sides` (item_id -> `MarkSide`, `PKG-FR-MARK-SIDE`) carries the follow-up answer
    for the conflicting items answered `SKIP_ALWAYS`, and holds an id only where a human
    gave that answer: an item missing from it is one nobody was asked about, which
    `_record_permanent_skips` treats as the target's own copy — the machine whose overwrite
    the permanent answer refused.
    """

    decisions: Mapping[str, Decision]
    was_interactive: bool
    snippets: Mapping[str, SnippetBodies] = field(default_factory=dict)
    unresolved: tuple[str, ...] = ()
    mark_sides: Mapping[str, MarkSide] = field(default_factory=dict)


def asks_for_a_decision(group: ReviewGroup) -> bool:
    """Whether `group` puts something to the user that they have to answer.

    A report-only group does not: it converges in neither direction, records nothing and
    offers no answer — the user is told about it and moves on. `PKG-FR-NO-TERMINAL` turns
    on this distinction rather than on whether a review printed anything, so a run with
    nobody to ask has decided everything there was to decide when every group is one of
    these (`sync_core.PackageSyncJob.execute`).
    """
    return group.action != _REPORT_ACTION


def _is_removal_direction(action: str) -> bool:
    return action in _REMOVAL_ACTIONS


def _is_unreproducible_group(action: str) -> bool:
    return action == UNREPRODUCIBLE_REVIEW_ACTION


def _asks_for_an_authored_body(action: str) -> bool:
    """A group whose only remaining answers need the user to write a shell body."""
    return action in _AUTHORING_ACTIONS


def _is_per_entry_snippet_group(action: str) -> bool:
    """A group resolved one entry at a time, with an editor behind at least one answer."""
    return action in _AUTHORING_ACTIONS or action == UNREPRODUCIBLE_UPDATE_REVIEW_ACTION


def _is_collateral_group(action: str) -> bool:
    return action == COLLATERAL_REVIEW_ACTION


def _is_repo_conflict_group(action: str) -> bool:
    return action == REPO_CONFLICT_REVIEW_ACTION


def _is_snippet_ownership_group(action: str) -> bool:
    return action == SNIPPET_OWNERSHIP_REVIEW_ACTION


def _is_repo_removal_group(action: str) -> bool:
    return action == REPO_REMOVAL_REVIEW_ACTION


def _asks_about_files(group: ReviewGroup) -> bool:
    """Whether this group is resolved on the one-file-at-a-time screen.

    Beyond the two dedicated actions, asked of the ENTRIES: `apt_sync`'s `apt.conf.d` groups
    are ordinary groups that qualify by carrying their files, not by being on a list.
    """
    if _is_repo_conflict_group(group.action) or _is_repo_removal_group(group.action):
        return True
    return any(entry.versions is not None or entry.content is not None for entry in group.entries)


def _is_promotable_group(action: str) -> bool:
    return action in _PROMOTABLE_ACTIONS


def _is_conflicting_group(action: str) -> bool:
    """A group whose items are on BOTH machines with different content, and whose permanent
    answer is therefore the one that needs a side (`PKG-FR-MARK-SIDE`).

    Both halves are asserted, not just the action value: a group that cannot be answered
    permanently at all cannot reach the follow-up, whatever it is called. Today that leaves
    the apt configuration files and nothing else — a snap's revision change carries its own
    sentinel action precisely because it may never be recorded
    (`PKG-FR-NO-MARK-ON-SNAP-REVISION`).
    """
    return action == _CHANGE_ACTION and _is_promotable_group(action)


# The keys that set a decision. `y` for the act, `s` for the answer that lasts one sync, and
# `x` — a cross, read as "exclude" — for the one that is recorded. NOT `n`: `y` and `n` read
# as a yes/no pair, so `n` invited "no, not now" from the answer that actually means never
# again. `a` is unavailable: it is conventionally Abort in a terminal prompt, and
# `decision_list` rejects it.
_APPLY_KEY = "y"
_SKIP_NOW_KEY = "s"
_SKIP_ALWAYS_KEY = "x"

# The words the decision column shows for the answers that are not the act. They are short
# because they share a column with the act verb, past the longest item on the screen; what
# each one commits the user to is said in the legend hint beside it, which has room for a
# sentence. `SKIP_NOW_WORD` is that word on every screen whatever the direction, so the key
# means one thing across a review — including the conflict screen, whose version-keeping is
# stated in its hint rather than in the word.
SKIP_NOW_WORD = "skip now"
KEEP_FOR_GOOD_WORD = "keep for good"

# Verbs whose sentences take "from" rather than "on": "remove from nomad", against "hold on
# nomad" and "change on nomad". A verb missing from the set reads correctly with "on", which
# is why they are enumerated rather than derived.
_VERBS_TAKING_FROM = frozenset({"remove", "delete"})


# Filled / hollow / crossed. The glyph is what carries the row's state, so the screen stays
# readable in a terminal whose background colours the user cannot distinguish.
_APPLY_GLYPH = "●"
_SKIP_ONCE_GLYPH = "○"
_SKIP_ALWAYS_GLYPH = "⊘"


def _group_act_word(group: ReviewGroup) -> str:
    """The verb the group's rows share, used for the act option's legend and column word.

    The commonest `action_label` rather than the first: it is the one the group title
    already names, so it is the one a row does NOT need to repeat.
    """
    counts = Counter(entry.action_label for entry in group.entries)
    return counts.most_common(1)[0][0] if counts else "apply"


def _default_decision(group: ReviewGroup) -> Decision:
    """Where a group's rows start before the user touches anything.

    Install-direction rows start applied; anything that removes, deletes or disables starts
    at skip-once — and so does the repository/remote overwrite, which moves software the
    target explicitly marked machine-specific, and any group that replaces content the
    target's own user wrote (`ReviewGroup.overwrites_authored_content`). Confirming a screen
    unread must never destroy or displace something the user did not choose.
    """
    if group.overwrites_authored_content:
        return Decision.SKIP_ONCE
    if _is_removal_direction(group.action) or _is_repo_conflict_group(group.action):
        return Decision.SKIP_ONCE
    return Decision.APPLY


@dataclass(frozen=True)
class ReviewPolicy:
    """What the command line answers about a review before anyone is asked (issue #245).

    `--apply-package-installs` and `--apply-package-removals` let an unattended run converge
    the source's package state. Each answers ONE direction, so a run can converge what the
    source has without also carrying out what it no longer has.

    A flag answers as the SOURCE dictates, not as the screen's own pre-selection suggests
    (`_default_decision`): a removal screen starts at skip-once because confirming it unread
    would destroy something, and `--apply-package-removals` is the user saying that this run
    they mean it. Neither flag ever produces `SKIP_ALWAYS`: a machine-specific mark is the
    user's own statement about one machine, and a run nobody is watching may not make one
    (`PKG-FR-APPLY-FLAGS-NO-MARK`).

    Deliberately narrower than "answer everything". `policy_decision` names the groups no
    flag answers, and each one is a question about THIS machine rather than about what the
    source has, so the source cannot stand in for the answer.
    """

    apply_installs: bool = False
    apply_removals: bool = False

    @property
    def answers_anything(self) -> bool:
        """Whether any flag is in force at all — a run with neither takes today's path
        untouched, prompt for prompt and warning for warning."""
        return self.apply_installs or self.apply_removals


def policy_decision(group: ReviewGroup, policy: ReviewPolicy) -> Decision | None:
    """The answer `policy` gives every entry of `group`, or `None` where no flag answers it.

    Whole groups, never single entries: a group IS one direction's question about one item
    class, which is exactly the granularity the two flags are stated at.

    The `None` cases are the issue's own out-of-scope list, and each is a question the
    source's state cannot answer:

    - report-only, which nobody answers at all (`asks_for_a_decision`);
    - `overwrites_authored_content` — today an `/etc/apt/apt.conf.d` file the target already
      holds, which states how the user's own apt behaves on that machine;
    - a repository conflict (`PKG-FR-REPO-CONFLICT`), which moves where software the target recorded
      machine-specific comes from;
    - an unreproducible item still to be resolved (`PKG-FR-MANUAL-RESOLUTION`), and the two
      menus the converge loop puts after a body that changed no version
      (`PKG-FR-VERSION-SNIPPET`) or that the target refused (`PKG-FR-MANUAL-FAIL-ITEM`): the
      only answers any of them offers are an authored shell body and a skip, and no flag can
      write one;
    - which of apt and the user put a package on the source (`PKG-FR-DEB-AMBIGUITY`), which
      is a fact about the past that the source's current state is precisely unable to
      settle — it is why the question exists — and whose act deletes a registry entry rather
      than adding or removing software, so neither direction flag speaks for it.

    A version difference whose body the source already holds is NOT in that list: replaying
    a recorded body is an install-direction act needing nothing authored, so
    `--apply-package-installs` answers it like any other addition. What the loop behind it
    then does with nobody to ask is its own rule — one attempt, then a warning.

    Everything else is one of the two directions. Removal covers `remove`/`delete`/`disable`,
    a repository or pin deletion, and the collateral question (`PKG-FR-COLLATERAL-MANUAL`) — a protected package an
    approved transaction would lose is a loss on the target, so it is the removal flag that
    speaks for it. Install-direction is the remainder: `install`/`add`/`enable`, and `change`,
    which converges an item both machines have to the source's version.
    """
    if not asks_for_a_decision(group):
        return None
    if group.overwrites_authored_content:
        return None
    if (
        _is_repo_conflict_group(group.action)
        or _asks_for_an_authored_body(group.action)
        or _is_snippet_ownership_group(group.action)
    ):
        return None
    if _is_removal_direction(group.action) or _is_collateral_group(group.action):
        return Decision.APPLY if policy.apply_removals else None
    return Decision.APPLY if policy.apply_installs else None


def policy_answers_any(groups: Sequence[ReviewGroup], policy: ReviewPolicy) -> bool:
    """Whether `policy` answers at least one of `groups`.

    The job's own test for "somebody answered this review" on a run with no terminal, where
    `ReviewOutcome.was_interactive` says only whether a HUMAN did (`sync_core`). Pure, so a
    job can ask it of groups it has not put to the reviewer yet.
    """
    return any(policy_decision(group, policy) is not None for group in groups)


def _answer_by_policy(
    groups: Sequence[ReviewGroup], policy: ReviewPolicy | None, log: logging.Logger
) -> tuple[dict[str, Decision], Sequence[ReviewGroup]]:
    """Split `groups` into the decisions `policy` supplies and the groups still to be put.

    What is left over is handed to the ordinary path rather than declined here, so a flag
    changes nothing about a group it does not answer: on a terminal the user is still asked,
    and without one the entries are still named in a warning and skipped for this run (`PKG-FR-NO-TERMINAL`).

    A `policy` of `None`, or one with no flag in force, answers nothing and returns `groups`
    untouched — which is what makes a run without the flags identical to one before they
    existed.
    """
    if policy is None or not policy.answers_anything:
        return {}, groups

    decisions: dict[str, Decision] = {}
    remaining: list[ReviewGroup] = []
    for group in groups:
        decision = policy_decision(group, policy)
        if decision is None:
            remaining.append(group)
            continue
        for entry in group.entries:
            decisions[entry.item_id] = decision

    if decisions:
        _log_policy_answers(decisions, policy, log)
    return decisions, tuple(remaining)


def _skip_always_word(group: ReviewGroup) -> str:
    """The word for the answer that is recorded and never asked about again.

    Said as this screen's own act, not as a generic "always skip": on a removal screen the
    item is on the target and the answer keeps it, while everywhere else the item is not
    there at all and the answer is that it never arrives. One word cannot be both.
    """
    if _is_removal_direction(group.action):
        return KEEP_FOR_GOOD_WORD
    return f"never {_group_act_word(group)}"


def _hints(group: ReviewGroup, source_hostname: str, target_hostname: str) -> tuple[str, str, str]:
    """The act / skip-now / skip-always sentences for this screen's legend.

    Each says what the answer DOES — the act named as itself on the machine it happens to,
    and each skip as the state it leaves behind plus how long that lasts. Not "proceed" or
    "leave nomad alone": a neutral word for the act is the same non-answer as "apply", and
    the user is reading these to find out what the key does, not to be reassured.

    The two skips share the act's own clause and differ only in the duration that follows —
    "for now, will be asked again next sync" against "for good, will not be asked again"
    (`PKG-FR-EFFECT-NOT-MECHANISM`, `PKG-FR-ANSWERS-AS-A-SET`). The mark's own effect on
    later runs is what the permanent answer states; what the mark stops pc-switcher doing
    is machinery the user cannot weigh a permanent answer against.

    Three shapes, because the answers genuinely differ by direction. A conflict is a choice
    between two versions of one file; an item already on the target is kept rather than
    refused; everything else arrives or does not.
    """
    verb = _group_act_word(group)
    if _is_repo_conflict_group(group.action):
        return (
            f"{target_hostname} changes this sync",
            f"keep {target_hostname}'s version; will be asked again next sync",
            "",
        )

    takes_from = verb in _VERBS_TAKING_FROM
    act = f"{verb} {'from' if takes_from else 'on'} {target_hostname}"
    now = (
        f"keep on {target_hostname} for now; will be asked again next sync"
        if takes_from
        else f"do not {verb} on {target_hostname} for now; will be asked again next sync"
    )
    # The permanent sentence takes the skip-now clause and swaps its duration, so each
    # branch here mirrors `_skip_always_word`'s own choice of verb. Whose machine the item
    # becomes is the second half: an item already on the target belongs to the target, and
    # one that has not arrived belongs to the machine it came from.
    if _is_removal_direction(group.action):
        holder = target_hostname
        permanent = f"keep on {target_hostname} for good"
    else:
        holder = target_hostname if group.action == _CHANGE_ACTION else source_hostname
        permanent = f"do not {verb} on {target_hostname} for good"
    return act, now, f"{permanent}; it is {holder}'s own, and will not be asked again"


def _options_for(group: ReviewGroup, *, source_hostname: str, target_hostname: str) -> tuple[DecisionOption, ...]:
    """The answers one group's screen offers — three, or two where `PKG-FR-SKIP-ONCE` records nothing.

    The same widget either way: the user sees a missing option in the legend rather than a
    differently-shaped prompt.
    """
    act_hint, now_hint, always_hint = _hints(group, source_hostname, target_hostname)
    options = [
        DecisionOption(
            value=Decision.APPLY,
            key=_APPLY_KEY,
            word=_group_act_word(group),
            glyph=_APPLY_GLYPH,
            is_act=True,
            hint=act_hint,
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_SKIP_NOW_KEY,
            word=SKIP_NOW_WORD,
            glyph=_SKIP_ONCE_GLYPH,
            hint=now_hint,
        ),
    ]
    if _is_promotable_group(group.action):
        options.append(
            DecisionOption(
                value=Decision.SKIP_ALWAYS,
                key=_SKIP_ALWAYS_KEY,
                word=_skip_always_word(group),
                glyph=_SKIP_ALWAYS_GLYPH,
                is_permanent=True,
                hint=always_hint,
            )
        )
    return tuple(options)


def _rows_for(group: ReviewGroup) -> tuple[DecisionRow, ...]:
    """One row per entry, with the group's own verb stripped off the label.

    Every row of an `AptSyncJob`/`PackageSyncJob` group carries the same `action_label` as
    its title's verb, so prefixing each row with it said the same word once per line. A row
    whose action genuinely differs keeps it, in both places it matters: as a prefix on the
    item, and as its own word in the decision column.
    """
    act_word = _group_act_word(group)
    default = _default_decision(group)
    return tuple(
        DecisionRow(
            row_id=entry.item_id,
            label=entry.label,
            default=default,
            prefix=None if entry.action_label == act_word else entry.action_label,
            act_word=None if entry.action_label == act_word else entry.action_label,
            detail=entry.detail,
        )
        for entry in group.entries
    )


def _snippet_authoring_note(target_hostname: str) -> str:
    """Read on the editor's own screen, so a user does not author a snippet that hangs the
    sync (T-02-18): the executor supplies no stdin, and a worked shape showing the
    DEBIAN_FRONTEND=noninteractive + dependency-fix pattern is cheaper to read here than to
    discover as a stuck sync. Said as what happens on the machine that will run it, rather
    than as a fact about the executor.

    It states the install-or-update contract too (`PKG-FR-VERSION-SNIPPET`): the body is replayed onto a machine
    that may already hold an older version, and an installer that no-ops over an existing
    tree is the one failure the run cannot fix on the author's behalf.
    """
    return (
        f"These commands run on {target_hostname} with nobody watching — there is no keyboard\n"
        "attached to them, so a command that asks a question (e.g. a debconf prompt) hangs the\n"
        f"sync instead of failing. {target_hostname} may already hold an OLDER version, so write\n"
        "this to install or to update, whichever applies. A typical shape:\n\n"
        "  sudo DEBIAN_FRONTEND=noninteractive dpkg --install /path/to/package.deb || \\\n"
        "  sudo DEBIAN_FRONTEND=noninteractive apt-get install --assume-yes --fix-broken\n"
    )


def _version_authoring_note(source_hostname: str, target_hostname: str) -> str:
    """The second editor's own screen: what the installed-version snippet has to do, and the
    one obligation pc-switcher cannot check for the author (`PKG-FR-VERSION-SNIPPET`, `PKG-FR-VERSION-SNIPPET`).

    Both machines are named because it runs on both, every sync, while the run is still
    planning — which is also why it must be read-only and why it is not covered by
    `--confirm-each-command`. Said as what happens on the machines rather than as a fact
    about `plan()`.
    """
    return (
        f"This runs on {source_hostname} AND on {target_hostname}, on every sync, before anything\n"
        "is proposed. It must print the version installed on whichever machine runs it — not the\n"
        "version the commands above would install — and it must change nothing: pc-switcher\n"
        "cannot check that and does not ask you to confirm it. The two machines' output is\n"
        "compared as text, so anything stable will do. A typical shape:\n\n"
        "  /opt/foo/bin/foo --version\n"
    )


# Shown in place of questionary's own multiline instruction, which offers "Alt+Enter or Esc
# then Enter" — two chords for one gesture, neither of which a user guesses.
_SNIPPET_FINISH_HINT = "(Ctrl-D to finish)\n>"


def _snippet_instruction(note: str) -> str:
    """The editor header for one body: its own note, then the finish key.

    On screen while the editor is open and gone from the scrollback once it is answered —
    the editor is erased whole on submit (`_capture_body`), so neither the note nor
    questionary's `(Ctrl-D to finish)` marker survives the answer (#236).
    """
    return f"\n{note}\n{_SNIPPET_FINISH_HINT}"


def _snippet_submit_bindings() -> KeyBindings:
    """Ctrl-D finishes the snippet: prompt_toolkit's own end-of-input gesture, and the one a
    user reaches for in a multi-line capture.

    Scoped to this editor only. Ctrl-D as an ABORT anywhere else stays unhandled — that is a
    separate question this does not reopen.
    """
    bindings = KeyBindings()

    def submit(event: KeyPressEvent) -> None:
        event.current_buffer.validate_and_handle()

    bindings.add(Keys.ControlD, eager=True)(submit)
    return bindings


_SNIPPET_SUBMIT_BINDINGS = _snippet_submit_bindings()

# questionary styles a prompt's ANSWER bold orange, which for a one-line answer is a
# highlight and for a multi-line editor is the whole thing the user is typing. A shell
# snippet is not an answer to be echoed back; it is text being written, and it reads as
# text.
_SNIPPET_STYLE = Style([("answer", "noinherit")])


def _snippet_record(title: str, body: str) -> Panel:
    """One body as the scrollback keeps it, once its editor has closed.

    Full width and uncut. questionary echoes an answer in the column to the RIGHT of the
    prompt's own text, which for a shell body — long lines by nature, under a title naming
    the item — is a gutter that wraps mid-token (#281). This is a panel of the review's own
    instead, printed under the question, so the width available to it is the terminal's.

    Uncut, unlike `_file_body`: that caps a body being printed so a question can be answered
    from it, and a body long enough to scroll its own question away is unanswerable. This one
    IS the record of what the user just wrote, and a record with lines missing is not one.

    `Text`, never a bare `str` — a shell body is full of `[...]` shapes Rich would read as
    console markup (T-02-02).
    """
    return Panel(Text(body), title=Text(title), border_style="cyan")


def _bare_item_name(label: str) -> str:
    """A review label with its trailing `(...)` parenthetical dropped.

    Item labels carry the version the machine holds — `tree (2.1.1-2ubuntu3)` — which a
    report line then states per machine anyway. Stripping the suffix rather than asking every
    manager for a second, version-free label: the parenthetical is the one shape every
    `label()` in the codebase shares, and a label that has none is returned untouched.
    """
    return _TRAILING_PARENTHETICAL.sub("", label)


# How many lines of one file body a decision screen prints. Generous for what these files
# actually are — an `apt.conf.d` fragment, a pin, a repository definition are a handful of
# lines each — and a cap at all because the body is whatever the machine turned out to hold:
# a file long enough to scroll its own question off the terminal is as unanswerable as the
# digest this printing replaced.
_MAX_BODY_LINES = 60


def _file_body(body: str) -> Text:
    """One file's content as a decision screen prints it — never a bare `str`, so a
    bracketed line inside a configuration file cannot reach Rich as markup (T-02-02).

    Says in words when there is nothing to print. An empty panel reads as "this file is
    empty", and that is a claim about the machine which a blank box should not be making on
    its own. A read that FAILED never gets this far — the probe fails the job on a non-zero
    exit (ADR-022) — so an empty body here is only ever a file that really is empty.

    The body's own trailing newline is dropped: inside a panel border it renders as an empty
    last line. A body past `_MAX_BODY_LINES` is cut, and the cut says how much is missing so
    what is on screen is never taken for the whole file.
    """
    stripped = body.rstrip("\n")
    if not stripped.strip():
        return Text("(this file has no content)", style="dim italic")
    lines = stripped.split("\n")
    if len(lines) <= _MAX_BODY_LINES:
        return Text(stripped)
    shown = Text("\n".join(lines[:_MAX_BODY_LINES]))
    shown.append(f"\n… {len(lines) - _MAX_BODY_LINES} more lines not shown", style="dim")
    return shown


def _print_subject(console: Console, *, noun: str, label: str) -> None:
    """The heading a screen with evidence opens on: what this screen is about, before the
    thing itself and before the question (`PKG-FR-SUBJECT-FIRST`, #287).

    A panel arriving first left the user reading a file body with no idea yet why it was on
    screen. The noun is the group's own singular word for one of its entries, so the heading
    reads "apt configuration file 99-pcsw-uat" rather than a bare filename; a group that
    carries none — one whose labels already say what they are — prints the label alone.
    """
    console.print()
    console.print(Text(f"{noun} {label}" if noun else label, style="bold"))


def _print_both_versions(entry: ReviewEntry, *, console: Console, source_hostname: str, target_hostname: str) -> None:
    """Print one entry's two whole versions, the SOURCE's first, under the heading naming it.

    Source first because it is the one the screen proposes: the question is whether that
    version travels, and the target's panel is what the answer would spend. That panel says
    what an approval would do to the target's copy, in the word beside the key, which is what
    makes the row's skip-once start legible rather than arbitrary (`_default_decision`,
    `PKG-FR-HARMLESS-DEFAULT`).
    """
    if entry.versions is None:
        return
    target_version, source_version = entry.versions
    target_title = f"On {target_hostname} now, would be overwritten by {source_hostname} version above"
    console.print(Panel(_file_body(source_version), title=Text(f"On {source_hostname}"), border_style="cyan"))
    console.print(Panel(_file_body(target_version), title=Text(target_title), border_style="yellow"))


def _render_group_panel(group: ReviewGroup) -> Panel:
    """Build the REPORT panel for one group — the non-interactive path only, where there is
    nothing to answer and this is all the user gets (`PKG-FR-NO-TERMINAL`).

    An interactive run never prints it: the decision screen lists the same items, and a
    panel above it made every group appear twice.

    A report group's lines are `name: finding`, with no verb: nothing acts on a reported
    condition, so the leading "report" named an action that does not exist, and the label's
    own version was the same number the finding then attributes to each machine.

    Package names, versions and stderr fragments come from package-manager output and
    must never reach a `Panel` as a bare `str` — Rich would parse `[...]`-shaped
    substrings as console markup and raise `MarkupError` (T-02-02).
    """
    body = Text()
    reported = group.action == _REPORT_ACTION
    for index, entry in enumerate(group.entries):
        if index:
            # Separator, not terminator: a newline after the last entry renders as an empty
            # final line inside the panel border.
            body.append("\n")
        if reported:
            body.append(_bare_item_name(entry.label), style="bold")
            if entry.detail:
                body.append(": ")
                body.append(entry.detail, style="dim")
            continue
        body.append(entry.action_label, style="bold")
        body.append(" ")
        body.append(entry.label)
        if entry.detail:
            body.append(" (")
            body.append(entry.detail, style="dim")
            body.append(")")
    return Panel(body, title=Text(group.title), border_style="cyan")


def _decisions_from_automation(groups: Sequence[ReviewGroup], raw: str) -> dict[str, Decision]:
    mapping: dict[str, str] = json.loads(raw)
    return {
        entry.item_id: Decision(mapping.get(entry.item_id, Decision.SKIP_ONCE.value))
        for group in groups
        for entry in group.entries
    }


# The unreproducible screens' own act: not a `Decision` at all, because answering it opens
# an editor and only what comes back decides whether the item is resolved.
_ADD_SNIPPET_VALUE = "add_snippet"
_ADD_SNIPPET_GLYPH = "◆"

# The key for "replace the recorded snippet before replaying it", on the two screens that
# already have a recorded one. `w` for write: `y` is spent on the act that replays what is
# there, and `x` on the permanent answer wherever one is offered.
_NEW_SNIPPET_KEY = "w"


def _unreproducible_options(
    source_hostname: str, target_hostname: str, verb: str = "install"
) -> tuple[DecisionOption, ...]:
    """The three answers for an item this run cannot reproduce yet (`PKG-FR-MANUAL-RESOLUTION`).

    In the review's own order — act, skip now, never — so the keys mean here what they mean
    on every other screen, and the act is the one that resolves the item rather than the one
    that is listed first because it is the interesting case.

    `verb` is the entry's own, because the same screen resolves two cases: software
    `target_hostname` does not have, which is installed, and software it has at another
    version, which is updated (`PKG-FR-VERSION-SNIPPET`). Calling the second one "install" would state something
    false about what is on the machine.
    """
    return (
        DecisionOption(
            value=_ADD_SNIPPET_VALUE,
            key=_APPLY_KEY,
            word=verb,
            glyph=_ADD_SNIPPET_GLYPH,
            is_act=True,
            hint=f"write a command snippet that {verb}s it; {target_hostname} runs it",
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_SKIP_NOW_KEY,
            word=SKIP_NOW_WORD,
            glyph=_SKIP_ONCE_GLYPH,
            hint=f"do not {verb} on {target_hostname} for now; will be asked again next sync",
        ),
        DecisionOption(
            value=Decision.SKIP_ALWAYS,
            key=_SKIP_ALWAYS_KEY,
            word=f"never {verb}",
            glyph=_SKIP_ALWAYS_GLYPH,
            is_permanent=True,
            hint=f"do not {verb} on {target_hostname} for good; it is {source_hostname}'s own, "
            "and will not be asked again",
        ),
    )


def _update_options(target_hostname: str) -> tuple[DecisionOption, ...]:
    """The three answers for an item both machines have at different versions (`PKG-FR-VERSION-SNIPPET`).

    No permanent answer, for `PKG-FR-NO-MARK-ON-SNAP-REVISION`'s reason one ecosystem over:
    nobody holds a version as a standing preference about one machine, and a mark would
    leave the two machines' records disagreeing about software neither would raise again.
    Skipping says what the user means and the difference surfaces on the next sync.
    """
    return (
        DecisionOption(
            value=Decision.APPLY,
            key=_APPLY_KEY,
            word="update",
            glyph=_APPLY_GLYPH,
            is_act=True,
            hint=f"run the recorded snippet on {target_hostname}",
        ),
        DecisionOption(
            value=_ADD_SNIPPET_VALUE,
            key=_NEW_SNIPPET_KEY,
            word="new snippet",
            glyph=_ADD_SNIPPET_GLYPH,
            # An act, exactly as it is on the retry screen: the rewritten body is RUN on the
            # target, so this changes the machine every bit as much as replaying the
            # recorded one does. Unmarked, it rendered in the skip colour.
            is_act=True,
            hint=f"rewrite the snippet first, then run it on {target_hostname}",
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_SKIP_NOW_KEY,
            word=SKIP_NOW_WORD,
            glyph=_SKIP_ONCE_GLYPH,
            hint=f"leave {target_hostname}'s version as it is for now; will be asked again next sync",
        ),
    )


def _retry_options(target_hostname: str) -> tuple[DecisionOption, ...]:
    """The narrowed menu after a snippet ran and moved no version (`PKG-FR-VERSION-SNIPPET`).

    Two answers, because the third has just been carried out and did nothing: replaying the
    same bytes again is the same no-op, and offering it would invite a loop with no exit.
    """
    return (
        DecisionOption(
            value=_ADD_SNIPPET_VALUE,
            key=_NEW_SNIPPET_KEY,
            word="new snippet",
            glyph=_ADD_SNIPPET_GLYPH,
            is_act=True,
            hint=f"rewrite the snippet, then run it on {target_hostname} again",
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_SKIP_NOW_KEY,
            word=SKIP_NOW_WORD,
            glyph=_SKIP_ONCE_GLYPH,
            hint=f"leave {target_hostname}'s version as it is for now; will be asked again next sync",
        ),
    )


def _failed_options(source_hostname: str, target_hostname: str, verb: str) -> tuple[DecisionOption, ...]:
    """The item's own three answers, reworded for a body the target REFUSED
    (`PKG-FR-MANUAL-FAIL-ITEM`).

    The same three the item was first offered, in the same order and on the same keys: a
    snippet that exits non-zero is a typo in the user's own text, not a new question, so the
    screen must not read as one. What changes is what each answer now costs — the act
    CORRECTS a body that exists rather than writing the first one, and either skip discards
    it, which is why both say so. Without that, "will be asked again next sync" would be a
    half-truth: the entry would still be on record and the next run would replay the same
    broken bytes rather than asking anything.

    The permanent answer survives here, unlike on the retry screen after a body that moved no
    version (`_retry_options`): that one is about a version, which nobody holds as a standing
    preference, while this one is about the software, which is exactly what a machine-specific
    mark is for.
    """
    return (
        DecisionOption(
            value=_ADD_SNIPPET_VALUE,
            key=_APPLY_KEY,
            word=verb,
            glyph=_ADD_SNIPPET_GLYPH,
            is_act=True,
            hint=f"correct the snippet that {verb}s it; {target_hostname} runs it",
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_SKIP_NOW_KEY,
            word=SKIP_NOW_WORD,
            glyph=_SKIP_ONCE_GLYPH,
            hint=f"do not {verb} on {target_hostname} for now; will be asked again next sync; "
            "the body that failed is dropped",
        ),
        DecisionOption(
            value=Decision.SKIP_ALWAYS,
            key=_SKIP_ALWAYS_KEY,
            word=f"never {verb}",
            glyph=_SKIP_ALWAYS_GLYPH,
            is_permanent=True,
            hint=f"do not {verb} on {target_hostname} for good; it is {source_hostname}'s own; "
            "the body that failed is dropped",
        ),
    )


async def _ask_about_one_item(  # noqa: PLR0913 - one decision screen's content; all but the entry keyword-only
    entry: ReviewEntry,
    *,
    console: Console,
    title: str,
    options: Sequence[DecisionOption],
    default: str,
    explanation: str | None = None,
    detail: str | None = None,
    body: str | None = None,
) -> str:
    """Put ONE item on a decision screen and return the answer's value.

    Some questions cannot be batched: a collateral package's answers name the change that
    causes it, and an unreproducible item's "install" answer opens an editor. Both were
    plain pickers of sentence-long choices, which made them the two screens in the review
    that looked nothing like the rest of it. The shape is what is shared here, not the
    batching — one row, the same glyphs, colours, keys and hint column.

    `explanation` sits between the title and the key legend, for a screen whose title states
    the concrete case and whose ground is a sentence rather than a row annotation. `detail`
    overrides the row's own line; the empty string suppresses it, which is what a screen
    whose title and explanation already carry `entry.detail` passes. `body` is pre-rendered
    ANSI text shown between the question and the answers (`decision_list`).

    Ctrl-C (`ask` returns `None`) is the caller's to interpret: what stopping means differs
    between an item that can be left undecided and one that cannot.
    """
    prompt = decision_list(
        title,
        rows=[
            DecisionRow(
                row_id=entry.item_id,
                label=entry.label,
                default=default,
                detail=entry.detail if detail is None else detail,
            )
        ],
        options=options,
        explanation=explanation,
        body=body,
    )
    answered: Mapping[str, str] | None = await _ask(prompt, console=console)
    if answered is None:
        raise SyncAbortedByUser(f"package review aborted at {entry.label!r} (Ctrl-C)")
    return answered[entry.item_id]


async def _capture_body(prompt_text: str, *, record_title: str, note: str, existing: str, console: Console) -> str:
    """Open one editor, print what it captured, and return it stripped.

    `prompt_text` INSTRUCTS — it is the line the user reads with an empty buffer in front of
    them, and it has to say what to type (#287). `record_title` LABELS the block left in the
    scrollback afterwards, where an instruction would be a leftover imperative over a body
    that is already written.

    The editor is erased whole when it closes (`erase_when_done`) and this reprints the
    result as the review's own block: the label, then the body full width under it. Two
    findings meet in that one flag. The authoring note and the finish marker are questionary's
    to draw and were the review's only screen that left its own instructions in the scrollback
    (#236); the body was echoed in the narrow column to the right of the title, wrapping shell
    lines mid-token (#281). Erasing settles both, and what stays behind is only what was
    written — so the scrollback keeps the record `PKG-FR-SNIPPET-VERBATIM` makes the registry
    keep.

    Nothing is printed for an empty capture: the caller re-prompts, and a panel saying the
    user wrote nothing is not a record of anything.

    `existing` prefills the buffer, which is what makes rewriting a recorded body an edit
    rather than a retype (`PKG-FR-VERSION-SNIPPET`): the body that did not converge is usually nearly right, and
    a blank editor invites a shorter, worse replacement. The empty string is an ordinary
    value here — a first authoring simply opens on nothing.

    Stripped once, here, before anything else sees it: the registry, the plan and the replay
    all get the same string, so what the user reads in the YAML file is exactly what runs
    (`PKG-FR-SNIPPET-VERBATIM`). That is not reasoning about the body (`PKG-FR-SNIPPET-VERBATIM`) — the editor's
    own trailing newlines and the blank lines a paste leaves behind are not something the
    user typed as part of the command, and they change nothing about what `bash -c` runs.
    """
    prompt = questionary.text(
        prompt_text,
        multiline=True,
        default=existing,
        instruction=_snippet_instruction(note),
        key_bindings=_SNIPPET_SUBMIT_BINDINGS,
        style=_SNIPPET_STYLE,
        erase_when_done=True,
    )
    captured: str | None = await _ask(prompt, console=console)
    body = captured.strip() if captured else ""
    if body:
        console.print(_snippet_record(record_title, body))
    return body


def _empty_snippet_refusal(item_id: str) -> str:
    """What the review says when an authoring editor came back empty — worded for however
    many editors that item opens (`PKG-FR-SNIPPET-VERBATIM`).
    """
    if carries_version_body(item_id):
        return "Neither snippet can be empty — enter both, or choose a skip."
    return "The snippet cannot be empty — enter one, or choose a skip."


async def _capture_bodies(
    entry: ReviewEntry,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
    recorded: SnippetBodies | None,
) -> SnippetBodies | None:
    """The bodies this item's registry entry takes, or `None` where an editor came back empty
    (`PKG-FR-VERSION-SNIPPET`).

    One editor for a package-backed item and two for an unowned path, decided by
    `carries_version_body` — the same predicate the registry parse applies, so what is
    authored here is what parses back. Asking for an installed-version body where dpkg, snap
    or flatpak answers that question would have the user write a command nothing ever runs.

    Each editor opens on whatever the item already had, which is how a rewrite that only
    needs the install half costs one keystroke.

    `None` for an empty capture of ANY body it asked for, which the caller turns into a
    re-prompt rather than a resolution (`PKG-FR-SNIPPET-VERBATIM`: an empty snippet is not an
    answer). A body of only spaces and newlines lands here as empty for the same reason it
    would replay as nothing at all.
    """
    install_body = await _capture_body(
        f"Enter the commands that install or update {entry.label} on {target_hostname}:",
        record_title=f"Install-or-update snippet for {entry.label}",
        note=_snippet_authoring_note(target_hostname),
        existing=recorded.install_body if recorded else "",
        console=console,
    )
    if not install_body:
        return None
    if not carries_version_body(entry.item_id):
        return SnippetBodies(install_body=install_body)
    version_body = await _capture_body(
        # INSTALLED in capitals, which is how every other line the editor screens carry
        # emphasises a word (`_snippet_authoring_note`'s OLDER, `_version_authoring_note`'s
        # AND): a questionary prompt is a plain string and renders no markup. The emphasis
        # is on the distinction that matters — the version on the machine, not the version
        # the install body would produce, which the note below the prompt then spells out.
        f"Enter the commands that print the version of the INSTALLED {entry.label}",
        record_title=f"Installed-version snippet for {entry.label}",
        note=_version_authoring_note(source_hostname, target_hostname),
        existing=recorded.version_body if isinstance(recorded, VersionedSnippetBodies) else "",
        console=console,
    )
    if not version_body:
        return None
    return VersionedSnippetBodies(install_body=install_body, version_body=version_body)


def _print_recorded_snippet(recorded: SnippetBodies | None, *, console: Console, title: str) -> None:
    """Print the install body already on record for this item, above the question about it.

    The answer is whether that body is still the right one — replay it, rewrite it first, or
    leave the version alone — and the screen used to ask it without ever showing the body
    (#281). Same shape as the pin file a deletion screen prints whole: the thing first, then
    the decision about the thing.

    Printed per attempt rather than once per entry, so a re-prompt after an empty capture
    puts the body back above the question rather than leaving it further up the scrollback.

    Nothing is printed where nothing is recorded — the resolve group, whose items have no
    snippet by definition. Only the install body: the version body is not what an update
    replays, and this is the block the question is about.

    Cut at `_file_body`'s cap, unlike the record `_snippet_record` keeps. A body long enough
    to scroll its own question off the terminal cannot be the ground for answering it.

    No blank line of its own: the heading naming the item prints one and stands directly
    above this, and the question below gets its own from `_ask`.

    `title` is the caller's, because the same block appears before three different questions
    and the tense is not the same on all three. A screen asking whether to run this body says
    it WOULD run; the two the converge loop puts after it has already run say what it did —
    that it moved no version, or that the machine refused it. One shared forward-looking title
    stated the wrong tense and the wrong fact on both of the latter.
    """
    if recorded is None:
        return
    console.print(Panel(_file_body(recorded.install_body), title=Text(title), border_style="cyan"))


def _would_run_title(target_hostname: str) -> str:
    """The recorded-snippet block's title before the body has run: the default every screen
    but the converge loop's two takes."""
    return f"Recorded snippet — would run on {target_hostname}"


async def _review_snippet_group(  # noqa: PLR0913 - screen content plus the two dicts it fills; all but the group keyword-only
    group: ReviewGroup,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
    decisions: dict[str, Decision],
    snippets: dict[str, SnippetBodies],
) -> None:
    """Resolve one per-entry snippet group, one item at a time (`PKG-FR-MANUAL-RESOLUTION`, `PKG-FR-VERSION-SNIPPET`).

    Three groups share this flow because they share its shape — one item per screen, because
    the answer that resolves it opens an editor — and differ only in the answers offered:

    - `UNREPRODUCIBLE_REVIEW_ACTION`: write a snippet, skip for now, or never do it here.
      All three are VALID resolutions (`PKG-FR-MANUAL-RESOLUTION`) and there is no fourth "genuinely undecided"
      outcome (decision 10 — unresolved must be unrepresentable in an interactive flow).
    - `UNREPRODUCIBLE_UPDATE_REVIEW_ACTION`: run the recorded snippet, rewrite it first, or
      leave the version alone this run. No permanent answer.
    - `UNREPRODUCIBLE_RETRY_REVIEW_ACTION`: the same two minus the act, put by the converge
      loop after a body that moved no version.
    - `UNREPRODUCIBLE_FAILED_REVIEW_ACTION`: the item's ORIGINAL three answers, put by the
      converge loop after a body the target refused (`PKG-FR-MANUAL-FAIL-ITEM`). The act
      corrects the body that failed rather than writing a first one, so the editor opens on
      it exactly as a rewrite does.

    Two exits are shared by all four:

    - Ctrl-C at the screen means the user wants to stop, so `_ask_about_one_item` aborts the
      ENTIRE sync with `SyncAbortedByUser` — never a per-item skip-and-mark-unresolved.
    - Choosing to write a snippet and then submitting an empty body, for any editor the item
      opens, is NOT accepted and does NOT fall through: the choice is re-prompted so the user
      must supply real bodies or pick an explicit skip.

    `ReviewGroup.recorded_bodies` carries what the registry already holds, so a rewrite opens
    on it; it is absent for the resolve group, whose items have nothing recorded by
    definition.
    """
    recorded = group.recorded_bodies or {}
    evidence_title = group.evidence_title or _would_run_title(target_hostname)
    is_update = group.action == UNREPRODUCIBLE_UPDATE_REVIEW_ACTION
    is_retry = group.action == UNREPRODUCIBLE_RETRY_REVIEW_ACTION
    is_failed = group.action == UNREPRODUCIBLE_FAILED_REVIEW_ACTION
    for entry in group.entries:
        verb = entry.action_label
        if is_update:
            options = _update_options(target_hostname)
            title = version_mismatch_title(entry.label, source_hostname, target_hostname)
            default = Decision.APPLY.value
        elif is_retry:
            options = _retry_options(target_hostname)
            title = group.title
            default = _ADD_SNIPPET_VALUE
        elif is_failed:
            # The item's own question again, worded by the job that first put it — the
            # answers are what the failure changes, not what is being asked.
            options = _failed_options(source_hostname, target_hostname, verb)
            title = group.title
            default = _ADD_SNIPPET_VALUE
        else:
            options = _unreproducible_options(source_hostname, target_hostname, verb)
            title = change_title(verb, f"{group.item_noun} {entry.label}", target_hostname)
            default = _ADD_SNIPPET_VALUE

        # Re-prompt until the entry is resolved by real bodies or an explicit answer. An
        # empty capture loops back here rather than manufacturing an unresolved item
        # (decision 10); a cancelled screen breaks out by aborting the whole sync.
        while True:
            # The heading only where there is something to head. An entry with nothing on
            # record shows no evidence, so its own question is the whole screen and a line
            # naming the item above it would say the title's subject twice.
            if entry.item_id in recorded:
                _print_subject(console, noun=group.item_noun, label=entry.label)
            _print_recorded_snippet(recorded.get(entry.item_id), console=console, title=evidence_title)
            selected = await _ask_about_one_item(entry, console=console, title=title, options=options, default=default)

            if selected in (Decision.SKIP_ALWAYS, Decision.SKIP_ONCE, Decision.APPLY):
                # Every one of these is a real decision (`PKG-FR-MANUAL-RESOLUTION`): the item is resolved, this
                # run or for good.
                decisions[entry.item_id] = Decision(selected)
                break

            bodies = await _capture_bodies(
                entry,
                console=console,
                source_hostname=source_hostname,
                target_hostname=target_hostname,
                recorded=recorded.get(entry.item_id),
            )
            if bodies is not None:
                snippets[entry.item_id] = bodies
                break

            console.print(Text(_empty_snippet_refusal(entry.item_id), style="yellow"))


# The key for "I installed it myself" on the ownership screen. `k` for keep, not `s`: `s` is
# `skip now` on every other screen and this answer is not a skip — it settles the question
# for this run by keeping the snippet, and the run goes on to say how to end the question for
# good.
_KEEP_SNIPPET_KEY = "k"


def _snippet_ownership_options(source_hostname: str, target_hostname: str) -> tuple[DecisionOption, ...]:
    """The two answers to "who put this package here" (`PKG-FR-DEB-AMBIGUITY`).

    No permanent answer, and neither of these is recorded anywhere: the question is about a
    fact on the source, and while that fact holds it is asked again every sync. Answering
    "apt did" removes the snippet, which is what ends the question by construction — nothing
    is left to contradict apt. Answering "I did" leaves both machines exactly as they were,
    so the screen that follows it says how to make apt stop offering the package.
    """
    return (
        DecisionOption(
            value=Decision.APPLY,
            key=_APPLY_KEY,
            word="apt did",
            glyph=_APPLY_GLYPH,
            is_act=True,
            hint=f"drop the snippet on {source_hostname} and {target_hostname}; the package is apt's on both",
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_KEEP_SNIPPET_KEY,
            word="I did",
            glyph=_SKIP_ONCE_GLYPH,
            hint=f"keep the snippet; asked again every sync while apt on {source_hostname} still offers the package",
        ),
    )


def _pin_guidance(package: str, source_hostname: str) -> Text:
    """How to make apt stop offering `package`, printed after the "I installed it" answer.

    The answer keeps a snippet for a package apt can still install, which is exactly the
    state the question is raised on — so without this the user has answered and learnt
    nothing about why they will be asked again next sync.

    Every claim here is one apt actually makes. A negative pin is what produces
    `Candidate: (none)`, which is the answer pc-switcher reads; it also makes the repository
    copy ineligible for an explicit `apt install`, which `apt-mark hold` does not — a hold
    defers apt's own automatic action and an explicit install overrides it. Neither takes the
    repository rows out of the version table, and the pin makes the package's security
    updates the user's to apply.
    """
    body = Text()
    body.append(f"apt on {source_hostname} still offers {package}, so this question comes back every sync.\n\n")
    body.append(f"To end it, write /etc/apt/preferences.d/keep-{package} on {source_hostname}:\n\n")
    body.append(f"    Package: {package}\n    Pin: release *\n    Pin-Priority: -1\n\n", style="bold")
    body.append(
        f"apt then answers 'Candidate: (none)' for {package}, pc-switcher reads the package as yours, and the "
        "question stops. That negative pin also makes the repository copy ineligible for an explicit "
        "'apt install'; 'apt-mark hold' is the weaker lever, deferring apt's automatic action only, and an "
        "explicit 'apt install' overrides it. Neither takes the repository rows out of 'apt-cache policy'. "
        f"Security updates for {package} become yours to apply."
    )
    return body


async def _review_snippet_ownership_group(
    group: ReviewGroup,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
    decisions: dict[str, Decision],
) -> None:
    """Ask, one package at a time, whether a recorded snippet or apt is what put it on the
    source (`PKG-FR-DEB-AMBIGUITY`).

    One item per screen for the reason the deletion screens are: the recorded snippet is
    printed whole above the question, and it is the evidence the question is answered on. A
    batch would print three or four bodies and then ask about all of them at once, by which
    point the first is off the top of the terminal.

    The two answers map onto `Decision` values so this screen needs no outcome field of its
    own and so the automation hook can drive it: `APPLY` is "apt did", the act that deletes
    the entry, and `SKIP_ONCE` is "I did", which changes nothing. `SKIP_ONCE` is also what an
    unanswered run leaves behind everywhere else, so the answer nobody gave is the one that
    keeps the snippet.

    The guidance is printed under the answer rather than above the question: it is what to do
    NEXT about a state the user has just confirmed, and printing it in front of the question
    would put a pin file in front of someone who is about to say the package is apt's.

    `entry.detail` (apt's own answer, composed by the job) and `entry.label` are untrusted
    package-manager text and reach the console only inside `Text` (T-02-02).
    """
    recorded = group.recorded_bodies or {}
    options = _snippet_ownership_options(source_hostname, target_hostname)
    for entry in group.entries:
        package = _bare_item_name(entry.label)
        _print_subject(console, noun=group.item_noun, label=entry.label)
        _print_recorded_snippet(recorded.get(entry.item_id), console=console, title=_would_run_title(target_hostname))
        selected = await _ask_about_one_item(
            entry,
            console=console,
            title=f"Who put {package} on {source_hostname}?",
            explanation=(
                f"{source_hostname} has an install snippet on record for it, and apt on {source_hostname} can "
                "install the package from a repository. Which of the two put it there is not something "
                "pc-switcher can tell."
            ),
            options=options,
            default=Decision.SKIP_ONCE,
        )
        decisions[entry.item_id] = Decision(selected)
        if Decision(selected) is Decision.SKIP_ONCE:
            console.print()
            console.print(
                Panel(
                    _pin_guidance(package, source_hostname),
                    title=Text(f"Keeping the snippet for {package}"),
                    border_style="cyan",
                )
            )


def _print_report_group(group: ReviewGroup, *, console: Console, target_hostname: str) -> None:
    """Print one report group — the conditions this manager found and cannot converge.

    A report, not a question: it is followed by the next screen, not by a prompt. The panel
    is the same one a non-interactive run prints, so a condition reads identically whether
    or not anyone was there.
    """
    console.print()
    console.print(_render_group_panel(group))
    console.print(Text(f"Nothing on {target_hostname} changes for these.", style="dim"))
    if group.note:
        console.print(Text(group.note, style="dim"))


async def _review_decision_group(  # noqa: PLR0913 - one screen's content plus the two dicts it fills; all but the group keyword-only
    group: ReviewGroup,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
    decisions: dict[str, Decision],
    mark_sides: dict[str, MarkSide],
) -> None:
    """Present one actionable group as a single screen and record every row's answer.

    The whole of `PKG-FR-SKIP-ONCE` in one pass: each row starts at `_default_decision` and ends wherever
    the user left it, so there is no leftover set to re-offer and no way for a screen asking
    about permanence to echo back an item's action. Every entry gets a decision, because the
    screen carries one per row from the moment it opens.

    Ctrl-C (`ask` returns `None`) aborts the WHOLE sync like every other review screen —
    never a silent fallthrough that leaves this and every later group undecided.

    `ReviewGroup.note` becomes the screen's explanation, between the title and the keys,
    where the group carries one. It used to reach a report group alone; a removal whose
    reach the rows cannot state — deleting a path leaves what the snippet dropped elsewhere
    behind — needs the same sentence in front of an answer rather than after it.
    """
    prompt = decision_list(
        group.title,
        rows=_rows_for(group),
        options=_options_for(group, source_hostname=source_hostname, target_hostname=target_hostname),
        explanation=group.note,
    )
    answered: Mapping[str, str] | None = await _ask(prompt, console=console)

    if answered is None:
        raise SyncAbortedByUser(f"package review aborted at {group.title!r} (Ctrl-C)")

    for entry in group.entries:
        decisions[entry.item_id] = Decision(answered[entry.item_id])

    # Every row was answered by the one confirm, so each entry's machine-specific follow-up
    # is put here — in row order, each after the answer that raises it, and only for the
    # rows that carry the permanent answer (`PKG-FR-MARK-SIDE`).
    for entry in group.entries:
        await _mark_side_if_permanent(
            group,
            entry,
            console=console,
            source_hostname=source_hostname,
            target_hostname=target_hostname,
            decisions=decisions,
            mark_sides=mark_sides,
        )


# The keys of the follow-up screen's three answers. The two machines are numbered in the
# order the screen lists them, so `<1>` is the first hostname on the block and `<2>` the
# second — which reads the same for any pair of hostnames. Neither an initial (two machines
# can share one, and one can be `a`, Abort's letter, which `decision_list` rejects) nor a
# role letter: `s` is `skip now` everywhere else, and one keystroke a line above its own
# question must not mean two things. `b` for `both`, the answer that names no machine.
#
# A digit is its own uppercase, so `decision_list` binds it to the focused row alone and
# leaves the bulk gesture off this screen's legend.
_MARK_SOURCE_KEY = "1"
_MARK_TARGET_KEY = "2"
_MARK_BOTH_KEY = "b"

# Left half / right half / whole. Which side of the pair the answer keeps is the whole
# question, so the glyphs say it without the words — the three column words are two
# hostnames and "both", which colour cannot distinguish and this screen tints identically
# anyway (every answer here is recorded).
_MARK_SOURCE_GLYPH = "◐"
_MARK_TARGET_GLYPH = "◑"
_MARK_BOTH_GLYPH = "●"


def _mark_side_options(source_hostname: str, target_hostname: str) -> tuple[DecisionOption, ...]:
    """The three answers to "whose own copy is this?" (`PKG-FR-MARK-SIDE`).

    Each names a machine and says what the answer leaves standing there, in one grammar
    across all three (`PKG-FR-ANSWERS-AS-A-SET`). What actually differs between them is
    where the mark is recorded and therefore how long it lives: a mark makes the item inert
    in both roles wherever it sits, so every one of these answers already stops the
    overwrite — but an entry is dropped once the machine holding it no longer has the item
    (`PKG-FR-MARK-LIFETIME`), which is what "while <machine> has it" states and what makes
    `both` more than a hedge.

    All three are `is_permanent`: this screen has no act and no one-sync answer, so there
    is nothing here the emphasis could distinguish it from, and understating a recorded
    answer is the error worth avoiding.
    """
    return (
        DecisionOption(
            value=MarkSide.SOURCE,
            key=_MARK_SOURCE_KEY,
            word=source_hostname,
            glyph=_MARK_SOURCE_GLYPH,
            is_permanent=True,
            hint=f"it is {source_hostname}'s own version; nothing overwrites it while {source_hostname} has it",
        ),
        DecisionOption(
            value=MarkSide.TARGET,
            key=_MARK_TARGET_KEY,
            word=target_hostname,
            glyph=_MARK_TARGET_GLYPH,
            is_permanent=True,
            hint=f"it is {target_hostname}'s own version; nothing overwrites it while {target_hostname} has it",
        ),
        DecisionOption(
            value=MarkSide.BOTH,
            key=_MARK_BOTH_KEY,
            word="both",
            glyph=_MARK_BOTH_GLYPH,
            is_permanent=True,
            hint=f"each version is its own machine's; nothing overwrites {source_hostname}'s while it has it, "
            f"nor {target_hostname}'s while it has it",
        ),
    )


async def _ask_mark_side(
    entry: ReviewEntry,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
) -> MarkSide:
    """Ask whose own copy ONE permanently-kept conflicting item is (`PKG-FR-MARK-SIDE`).

    Put immediately after the answer that raises it, on the screen that answer was given
    on: the item's name and both machines' whole versions of it are directly above, which
    is what "whose copy is this one" has to be read off — nobody can answer it from a
    filename. Collected into one screen at the end of the review instead, it arrived once
    every body it is about had scrolled away, and had to reprint them all to be answerable
    at all.

    A follow-up rather than a fourth answer on the item's own screen, because the question
    exists only where the answer was permanent. Folding it in would have put five answers on
    every conflict row — three of them the same decision under three names — and asked about
    a side on rows that will never have a mark.

    The row does NOT start answered (`decision_list.UNANSWERED`), and `<enter>` is refused
    until it carries a key, naming it while it does not. This question exists precisely
    because neither machine is the holder by right, so any default would pick one of the two
    real answers on the user's behalf — and the answer is permanent, deciding which machine
    keeps its copy and how long the mark survives. A confirmed-unread screen must not be
    indistinguishable from a decision. It is the one screen with no harmless answer to start
    on, which is why `PKG-FR-HARMLESS-DEFAULT` names it rather than being contradicted by
    it.

    Ctrl-C aborts the whole sync like every other screen in the review.
    """
    prompt = decision_list(
        "Kept for good — whose own version is it?",
        rows=[DecisionRow(row_id=entry.item_id, label=entry.label, default=UNANSWERED, detail=entry.detail)],
        explanation=(
            f"{source_hostname} and {target_hostname} both have this, with different content, so neither "
            "version travels from now on. Naming a machine says whose copy the answer is about, and the "
            "answer lasts as long as that machine still has the item."
        ),
        options=_mark_side_options(source_hostname, target_hostname),
    )
    answered: Mapping[str, str] | None = await _ask(prompt, console=console)
    if answered is None:
        raise SyncAbortedByUser(
            f"package review aborted at the machine-specific follow-up for {entry.label!r} (Ctrl-C)"
        )
    return MarkSide(answered[entry.item_id])


async def _mark_side_if_permanent(  # noqa: PLR0913 - one entry's follow-up plus both machine names; all but the group keyword-only
    group: ReviewGroup,
    entry: ReviewEntry,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
    decisions: Mapping[str, Decision],
    mark_sides: dict[str, MarkSide],
) -> None:
    """Put the machine-specific question for `entry`, where its own answer raised it.

    The two conditions are read here so every screen that can raise the question asks it the
    same way: the group is one whose items are on both machines with differing copies
    (`_is_conflicting_group`), and this entry's own decision is the permanent one. Both are
    known as soon as the entry is answered — on a per-entry screen at its own prompt, and on
    a batch screen at the confirm that answers every row — so nothing has to wait for the
    rest of the review.
    """
    if not _is_conflicting_group(group.action) or decisions.get(entry.item_id) is not Decision.SKIP_ALWAYS:
        return
    mark_sides[entry.item_id] = await _ask_mark_side(
        entry, console=console, source_hostname=source_hostname, target_hostname=target_hostname
    )


# The collateral screen's third answer. Not a decision about the item — it ends the run —
# so it carries a value no `Decision` has, and `q` for quit rather than a letter the other
# screens spend on an answer.
_STOP_SYNC_VALUE = "stop_sync"
_STOP_SYNC_KEY = "q"
_STOP_SYNC_GLYPH = "■"


def _collateral_options(entry: ReviewEntry, target_hostname: str) -> tuple[DecisionOption, ...]:
    """The three answers `PKG-FR-COLLATERAL-MANUAL` requires for one collateral package.

    The act and skip sentences come from the entry (`answer_hints`), because they name the
    change that causes the collateral and what it does — "remove fortunes-min from nomad, so
    fortunes is removed as well" — which differs per item and will differ more as removals
    stop being the only cause. A caller that supplies none gets sentences that are true of
    every collateral item and specific to none.
    """
    act_hint, skip_hint = entry.answer_hints or (
        f"the change described above is applied on {target_hostname}",
        f"keep {entry.label} on {target_hostname}; the change that would touch it is dropped from this sync; "
        "will be asked again next sync",
    )
    return (
        DecisionOption(
            value=Decision.APPLY,
            key=_APPLY_KEY,
            word=entry.action_label,
            glyph=_APPLY_GLYPH,
            is_act=True,
            hint=act_hint,
        ),
        DecisionOption(
            value=Decision.SKIP_ONCE,
            key=_SKIP_NOW_KEY,
            word=SKIP_NOW_WORD,
            glyph=_SKIP_ONCE_GLYPH,
            hint=skip_hint,
        ),
        DecisionOption(
            value=_STOP_SYNC_VALUE,
            key=_STOP_SYNC_KEY,
            word="stop the sync",
            glyph=_STOP_SYNC_GLYPH,
            hint=f"nothing more is changed on {target_hostname}; what earlier jobs already did stays done",
        ),
    )


async def _review_collateral_group(
    group: ReviewGroup,
    *,
    console: Console,
    target_hostname: str,
    decisions: dict[str, Decision],
) -> None:
    """Resolve one `COLLATERAL_REVIEW_ACTION` group's entries, one at a time, with the
    three-way choice `PKG-FR-COLLATERAL-MANUAL` requires for a package the pending transaction would remove,
    downgrade or upgrade behind the user's back: let it happen, protect the package, or
    stop. Never a row on a decision screen — losing a package the user chose to have is not
    the same question as approving an install off a list.

    What is protected is a fact about the TARGET (`Collateral.protected`): its own
    `apt-mark showmanual` set, plus the packages that machine marked machine-specific.
    Either the user asked for the package on the machine being changed, or they told this
    tool to leave it alone there. Which of the two applies to THIS package is the second
    half of `entry.detail`, composed by `Collateral` — the only layer that knows the ground
    — and is printed as the screen's explanation, under the case it is the ground for.

    The decision is recorded against `entry.item_id`: proceed records `Decision.APPLY`,
    protect records `Decision.SKIP_ONCE`. `Collateral.resolve` maps that onto the changes
    that CAUSE the collateral — APPLY lets them proceed and allows the collateral
    removal, SKIP_ONCE leaves exactly those unapproved. Stopping
    raises `SyncAbortedByUser` — the existing user-decline control-flow exception, caught
    once at WARNING by both the orchestrator and the CLI — naming the collateral package.
    That ends the WHOLE pc-switcher sync, not just this job: the orchestrator's per-job
    handler re-raises it untouched (`_run_jobs_in_task_group`), so no later job runs and
    `run()` records the session ABORTED. The choice says so, because "abort" alone reads
    like "abort this question".

    Every untrusted label/detail is wrapped in `Text` before it reaches the console, so a
    package name containing bracket characters cannot trigger the Rich markup crash the
    phase already guards against (T-02-02).
    """
    for entry in group.entries:
        # The question IS this one package, so its title is this one case — "Removing
        # fortunes-min on nomad would remove fortunes" — and `group.title`, which has to be
        # true of every entry at once, stays the heading of the report a run with no
        # terminal prints. `Collateral._item` composes the detail as the finding, a newline,
        # then the ground; the finding is the question and the ground is why it is being
        # asked, so they land above the legend rather than under the row.
        finding, _, ground = (entry.detail or "").partition("\n")
        selected = await _ask_about_one_item(
            entry,
            console=console,
            title=finding or group.title,
            explanation=ground or None,
            detail="",
            options=_collateral_options(entry, target_hostname),
            default=Decision.SKIP_ONCE,
        )

        if selected == Decision.APPLY:
            decisions[entry.item_id] = Decision.APPLY
        elif selected == _STOP_SYNC_VALUE:
            raise SyncAbortedByUser(
                f"{entry.label} on {target_hostname} would have been removed or downgraded; the whole sync was "
                "stopped in the package review"
            )
        else:
            # Skip now: leave the causing changes unapproved for this run, so the collateral
            # is not removed.
            decisions[entry.item_id] = Decision.SKIP_ONCE


def _canvas(console: Console) -> tuple[Console, StringIO]:
    """A console rendering into a buffer at `console`'s width and colours, for a question
    screen's body: what a question is about is drawn inside its `decision_list` screen,
    between the question and the answers, never printed above the question (ruled by the
    user)."""
    rendered = StringIO()
    canvas = Console(
        file=rendered,
        width=console.width,
        force_terminal=console.is_terminal,
        color_system=console.color_system,  # pyright: ignore[reportArgumentType] - same names Console accepts
        highlight=False,
    )
    return canvas, rendered


# Below this many columns two side-by-side halves are too narrow to read a config line in,
# so a changed file is shown as a unified diff instead.
_SIDE_BY_SIDE_MIN_WIDTH = 100

_REMOVED_STYLE = "red"
_ADDED_STYLE = "green"


def _print_file_change(
    console: Console, target_body: str, source_body: str, *, target_hostname: str, source_hostname: str
) -> None:
    """Print how a file differs between the two machines: the target's version on the left,
    the source's on the right, aligned line by line with removed lines marked `-` in red and
    added ones `+` in green. Every line is shown, not a context window: a config file is
    short, and a changed line read without its neighbours is how a setting gets misread.

    On a terminal narrower than `_SIDE_BY_SIDE_MIN_WIDTH`, a unified diff instead — two
    halves of a narrow screen fold every line into fragments.

    Every body line is wrapped in `Text`, never parsed as markup (T-02-02).
    """
    target_lines = target_body.splitlines()
    source_lines = source_body.splitlines()
    target_title = f"On {target_hostname} now"
    source_title = f"On {source_hostname}"

    if target_lines == source_lines:
        # Same lines, different digest: the difference is invisible line by line. Credentials
        # are among the reasons, because `ReviewEntry` redacts both bodies at construction.
        console.print(
            Text(
                "The two versions differ only in line endings, a trailing newline or a credential hidden here.",
                style="dim",
            )
        )
        return

    if console.width < _SIDE_BY_SIDE_MIN_WIDTH:
        context = max(len(target_lines), len(source_lines))
        for line in difflib.unified_diff(
            target_lines, source_lines, fromfile=target_title, tofile=source_title, n=context, lineterm=""
        ):
            style = None
            if line.startswith("-"):
                style = _REMOVED_STYLE
            elif line.startswith("+"):
                style = _ADDED_STYLE
            elif line.startswith("@@"):
                style = "cyan"
            console.print(Text(line, style=style or ""))
        return

    table = Table(box=box.SQUARE, expand=True, show_lines=False, padding=(0, 1))
    table.add_column(Text(target_title), ratio=1, overflow="fold")
    table.add_column(Text(source_title), ratio=1, overflow="fold")
    matcher = difflib.SequenceMatcher(a=target_lines, b=source_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for left, right in zip(target_lines[i1:i2], source_lines[j1:j2], strict=True):
                table.add_row(Text(f" {left}"), Text(f" {right}"))
            continue
        for left, right in zip_longest(target_lines[i1:i2], source_lines[j1:j2]):
            table.add_row(
                Text(f"-{left}", style=_REMOVED_STYLE) if left is not None else Text(""),
                Text(f"+{right}", style=_ADDED_STYLE) if right is not None else Text(""),
            )
    console.print(table)


# Rows a question screen needs around its body: the question, the key legend with its
# wrapped hints, and the answer row with its detail.
_SCREEN_ROWS_AROUND_BODY = 14


def _print_file_evidence(
    canvas: Console, group: ReviewGroup, entry: ReviewEntry, *, source_hostname: str, target_hostname: str
) -> None:
    """Draw what one entry's question is about; nothing for an entry that carries no file.

    A repository or remote conflict shows both whole versions and never a diff — the user's
    own position is that a diff of two repository definitions is not readable, and the
    question is which of the two the machine should have (`PKG-FR-REPO-CONFLICT`). Any other
    file both machines have is a settings file, where what changes IS the question, so it is
    a diff (`PKG-FR-APTCONF`). A file only one machine has is shown whole, titled with the
    machine holding it.
    """
    if entry.versions is not None:
        if _is_repo_conflict_group(group.action):
            _print_both_versions(
                entry, console=canvas, source_hostname=source_hostname, target_hostname=target_hostname
            )
            return
        target_body, source_body = entry.versions
        _print_file_change(
            canvas, target_body, source_body, target_hostname=target_hostname, source_hostname=source_hostname
        )
    elif entry.content is not None:
        on_target = _is_removal_direction(group.action)
        holder, style = (target_hostname, "yellow") if on_target else (source_hostname, "cyan")
        canvas.print(Panel(_file_body(entry.content), title=Text(f"On {holder}"), border_style=style))


async def _review_file_group(  # noqa: PLR0913 - one screen's content plus the two dicts it fills; all but the group keyword-only
    group: ReviewGroup,
    *,
    console: Console,
    source_hostname: str,
    target_hostname: str,
    decisions: dict[str, Decision],
    mark_sides: dict[str, MarkSide],
) -> None:
    """Resolve a group whose question is about files, one entry at a time: a repository or
    pin deletion, a repository or remote conflict, and apt's own configuration.

    One at a time, ruled by the user: a batch asked about bodies that had already scrolled
    away. The file is part of the question screen — the question naming it, then the file,
    then the answers (also ruled by the user; `PKG-FR-SUBJECT-FIRST`). A body too tall for
    that is printed above the question instead, under a heading naming the file, because the
    prompt would clip it without saying so and the user would answer about lines never shown.

    The ANSWERS and the starting point come from the group, not from this screen: a deletion
    and a conflict have two answers, the apt configuration the ordinary three, and an
    overwrite of what the target's user wrote starts at skip-once (`_default_decision`).

    The title names the ENTRY, not the group: one row is on screen, and "Update apt
    configuration files on nomad?" over it reads as an offer to answer for all of them at
    once (#277).

    Every untrusted string is wrapped in `Text` before it reaches Rich, so a bracketed line
    inside a configuration file cannot trigger the markup crash (T-02-02).
    """
    options = _options_for(group, source_hostname=source_hostname, target_hostname=target_hostname)
    for entry in group.entries:
        canvas, rendered = _canvas(console)
        _print_file_evidence(canvas, group, entry, source_hostname=source_hostname, target_hostname=target_hostname)
        body = rendered.getvalue() or None
        if body is not None and body.count("\n") + _SCREEN_ROWS_AROUND_BODY > console.height:
            _print_subject(console, noun=group.item_noun, label=entry.label)
            console.print(Text.from_ansi(body))
            body = None
        subject = f"{group.item_noun} {entry.label}" if group.item_noun else entry.label
        decisions[entry.item_id] = Decision(
            await _ask_about_one_item(
                entry,
                console=console,
                title=change_title(entry.action_label, subject, target_hostname),
                options=options,
                default=_default_decision(group),
                body=body,
            )
        )
        await _mark_side_if_permanent(
            group,
            entry,
            console=console,
            source_hostname=source_hostname,
            target_hostname=target_hostname,
            decisions=decisions,
            mark_sides=mark_sides,
        )


def _log_policy_answers(decisions: Mapping[str, Decision], policy: ReviewPolicy, log: logging.Logger) -> None:
    """Say that the command line answered, and with which flag (`PKG-FR-LOG-DECISIONS`).

    The per-item decision lines a job writes afterwards read the same whoever gave the
    answer, so without this one line the log of an unattended run cannot be told from the log
    of a run somebody sat through. A count and the flags, not the item names: each item is
    named on its own line already.
    """
    flags = " ".join(
        flag
        for flag, enabled in (
            ("--apply-package-installs", policy.apply_installs),
            ("--apply-package-removals", policy.apply_removals),
        )
        if enabled
    )
    log.info("%d review item(s) answered by the command line, unasked: %s", len(decisions), flags)


def _warn_every_item_unasked(groups: Sequence[ReviewGroup], log: logging.Logger) -> None:
    """Name every item a run with no terminal could not ask about (`PKG-FR-LOG-DECISIONS`).

    Names, not a count: every one of them is declined for this run, and a number says which
    items were declined to nobody.
    """
    for group in groups:
        for entry in group.entries:
            log.warning("%s — not asked, declined for this run (no TTY): %s", group.title, entry.label)


async def review_items(  # noqa: PLR0913 - review surface plus both machine names; all but the groups keyword-only
    groups: Sequence[ReviewGroup],
    *,
    console: Console,
    ui: PausableUI,
    source_hostname: str,
    target_hostname: str,
    logger: logging.Logger | None = None,
    policy: ReviewPolicy | None = None,
) -> ReviewOutcome:
    """Present every group as one decision screen and return the user's decisions.

    Both machine names are required, not defaulted: every screen here names the machine an
    answer acts on, and "the target" is a word for the tool's own plumbing rather than for
    either of the user's computers. A caller that cannot name them has no business asking
    these questions.

    `policy` is the command line's own answer to whole groups (`ReviewPolicy`, issue #245),
    applied FIRST and to nothing else: the groups it answers are never put to anyone, and
    every remaining group takes the path below unchanged. Answering here rather than in the
    caller is what puts one flag in front of every review this module serves, the collateral
    question `apt_sync` asks mid-apply included (`PKG-FR-ASK-AGAIN`). The returned
    `was_interactive` stays a statement about a HUMAN — a policy-answered set was decided by
    nobody, so a run whose every group the flags answered comes back False and records no
    machine-specific mark (`sync_core._record_permanent_skips`).

    Non-interactive runs (`is_interactive(console)` is False) prompt for nothing: every
    item comes back `SKIP_ONCE`, nothing is recorded permanently, one warning NAMES each
    item nobody could be asked about (`_warn_every_item_unasked`), and the group panels are
    printed as the report (`PKG-FR-NO-TERMINAL`).
    Interactive runs hand `ui`'s live display over around the blocking prompts (dispatched
    via `asyncio.to_thread`) and take it back however the block ends, so the display is
    always returned even if a prompt raises. They print no group panel: the screen lists
    the items itself, and its answered form stays in the scrollback as the record.

    The handover happens only where a question is actually going to be PUT
    (`asks_for_a_decision` over the groups, `_display_handed_over`). A review holding
    nothing, or nothing but report-only groups, answers nothing; its groups still print,
    through the running display.

    One further screen can follow an item's own answer on an interactive run:
    `_mark_side_if_permanent`, for a conflicting item answered permanently
    (`PKG-FR-MARK-SIDE`). Both paths that return early — no TTY, and the automation
    environment — leave `mark_sides` empty, which is what keeps a permanent answer nobody
    gave from also choosing a machine.
    """
    log = logger if logger is not None else _logger

    by_policy, groups = _answer_by_policy(groups, policy, log)

    # Whatever the flags left over goes through unchanged, the empty set included: a review
    # the flags answered whole reaches the branches below with no groups, which is what an
    # empty plan already does — nothing left to ask, so nothing is paused for, and
    # `was_interactive` still says only whether there was a terminal.
    automation_raw = os.environ.get(PACKAGE_REVIEW_AUTOMATION_ENV)
    if automation_raw is not None:
        return ReviewOutcome(
            decisions={**by_policy, **_decisions_from_automation(groups, automation_raw)}, was_interactive=True
        )

    if not is_interactive(console):
        _warn_every_item_unasked(groups, log)
        for group in groups:
            console.print(_render_group_panel(group))
        decisions = {
            **by_policy,
            **{entry.item_id: Decision.SKIP_ONCE for group in groups for entry in group.entries},
        }
        # `PKG-FR-NO-TERMINAL`: no capture is ever offered without a TTY, so every unreproducible item
        # is unresolved by construction — never a snippet, never a recorded decision.
        non_interactive_unresolved = tuple(
            entry.item_id for group in groups if _is_unreproducible_group(group.action) for entry in group.entries
        )
        return ReviewOutcome(decisions=decisions, was_interactive=False, unresolved=non_interactive_unresolved)

    decisions: dict[str, Decision] = dict(by_policy)
    snippets: dict[str, SnippetBodies] = {}
    # `_mark_side_if_permanent` needs no test of its own here: it can only follow a permanent
    # answer on a decision group, so a review that puts no question cannot reach it either.
    mark_sides: dict[str, MarkSide] = {}
    with _display_handed_over(ui, for_a_question=any(asks_for_a_decision(group) for group in groups)):
        for group in groups:
            if group.action == _REPORT_ACTION:
                # Nothing to answer (ruled by the user): a reported condition converges in
                # neither direction and records nothing, so both answers it used to offer
                # left the machines and the next run identical. Printing it and moving on
                # is what it always was.
                _print_report_group(group, console=console, target_hostname=target_hostname)
                for entry in group.entries:
                    decisions[entry.item_id] = Decision.SKIP_ONCE
                continue

            if _is_per_entry_snippet_group(group.action):
                await _review_snippet_group(
                    group,
                    console=console,
                    source_hostname=source_hostname,
                    target_hostname=target_hostname,
                    decisions=decisions,
                    snippets=snippets,
                )
                continue

            if _is_collateral_group(group.action):
                await _review_collateral_group(
                    group, console=console, target_hostname=target_hostname, decisions=decisions
                )
                continue

            if _is_snippet_ownership_group(group.action):
                await _review_snippet_ownership_group(
                    group,
                    console=console,
                    source_hostname=source_hostname,
                    target_hostname=target_hostname,
                    decisions=decisions,
                )
                continue

            if _asks_about_files(group):
                await _review_file_group(
                    group,
                    console=console,
                    source_hostname=source_hostname,
                    target_hostname=target_hostname,
                    decisions=decisions,
                    mark_sides=mark_sides,
                )
                continue

            await _review_decision_group(
                group,
                console=console,
                source_hostname=source_hostname,
                target_hostname=target_hostname,
                decisions=decisions,
                mark_sides=mark_sides,
            )

    # An interactive review can no longer leave anything unresolved (decision 10): the
    # unreproducible flow re-prompts or aborts, and a decision screen's abort raises above —
    # so `unresolved` is always empty here. It stays populated only on the non-interactive
    # path (`PKG-FR-NO-TERMINAL` reporting).
    return ReviewOutcome(
        decisions=decisions, was_interactive=True, snippets=snippets, unresolved=(), mark_sides=mark_sides
    )


async def ask_gate(  # noqa: PLR0913 - one two-answer screen's content; all keyword-only
    *,
    title: str,
    message: str,
    proceed_label: str,
    stop_label: str,
    console: Console,
    ui: PausableUI,
    logger: logging.Logger | None = None,
) -> bool | None:
    """Ask one two-answer question about the MACHINE, before the review it precedes.

    Sibling of `review_items`, not a group inside it: both callers ask something whose
    answer decides what the review holds, so neither can be a row inside one. `apt_sync`'s
    Ubuntu Pro gate asks whether the job may run at all, and one of its answers means there
    is no review to present; `manual_installs_sync` asks whether an unowned `/opt` directory
    is one application or a publisher's shelf (`PKG-FR-MANUAL-OPT-SHAPE`), and the answer
    decides which items the review lists. It reuses this module for the pause-ask-resume
    `finally` and the interactivity test, which is the only place in the codebase that knows
    how to run a blocking `questionary` prompt under the Rich live display.

    True is the proceed answer and False the stop answer. `None` means nobody was there to
    ask — the caller owns that fallback, because "no TTY" means something different to
    every question. There is deliberately NO automation-environment hook: the answer here
    can require the user to go and change the other machine, which no scripted value can
    stand in for.

    Ctrl-C aborts the whole sync (`SyncAbortedByUser`), matching every decision screen.
    `title` and `message` are rendered as `Text`, never markup (T-02-02).
    """
    log = logger if logger is not None else _logger

    if not is_interactive(console):
        log.warning("%s — not asked, no TTY", title)
        return None

    ui.pause()
    try:
        console.print()
        console.print(Panel(Text(message), title=Text(title), border_style="yellow"))
        prompt = prompt_navigation.select(
            title,
            choices=[
                questionary.Choice(title=proceed_label, value=True),
                questionary.Choice(title=stop_label, value=False),
            ],
        )
        selected = await _ask(prompt, console=console)
    finally:
        ui.resume()

    if selected is None:
        raise SyncAbortedByUser(f"sync aborted at a gate question (Ctrl-C): {title}")
    return bool(selected)


@runtime_checkable
class Reviewer(Protocol):
    """A package job's review seam (`PKG-FR-BATCHED`): given the groups one job planned, return that
    job's decisions.

    Injected through `JobContext.reviewer` exactly as `Confirmer` is through
    `JobContext.confirmer`, so a `PackageSyncJob.execute()` reaches its own review without
    any component outside the job owning it. Each job reviews its own groups before its own
    first mutating command; there is no cross-manager review.
    """

    async def review(self, groups: Sequence[ReviewGroup]) -> ReviewOutcome: ...

    async def ask_gate(self, *, title: str, message: str, proceed_label: str, stop_label: str) -> bool | None: ...


class TerminalUIReviewer:
    """`Reviewer` backed by the Rich console and the live `TerminalUI`.

    A thin adapter: `review()` forwards to `review_items`, which keeps every behaviour it
    has — the command line's own answers, the automation-environment hook, the
    non-interactive path, and the pause/resume `finally` that lets the blocking prompt run
    inside the job TaskGroup. Mirrors `TerminalUIConfirmer`'s shape (console + UI + optional
    logger), constructed once by the orchestrator.

    `policy` is held here rather than passed per call so every review this one object serves
    is answered by the same flags, whichever job or round asks (issue #245).
    """

    def __init__(  # noqa: PLR0913 - one adapter's collaborators plus both machine names; all but the first two keyword-only
        self,
        console: Console,
        ui: PausableUI,
        *,
        source_hostname: str,
        target_hostname: str,
        logger: logging.Logger | None = None,
        policy: ReviewPolicy | None = None,
    ) -> None:
        self._console = console
        self._ui = ui
        self._source_hostname = source_hostname
        self._target_hostname = target_hostname
        self._logger = logger
        self._policy = policy

    async def review(self, groups: Sequence[ReviewGroup]) -> ReviewOutcome:
        return await review_items(
            groups,
            console=self._console,
            ui=self._ui,
            source_hostname=self._source_hostname,
            target_hostname=self._target_hostname,
            logger=self._logger,
            policy=self._policy,
        )

    async def ask_gate(self, *, title: str, message: str, proceed_label: str, stop_label: str) -> bool | None:
        return await ask_gate(
            title=title,
            message=message,
            proceed_label=proceed_label,
            stop_label=stop_label,
            console=self._console,
            ui=self._ui,
            logger=self._logger,
        )
