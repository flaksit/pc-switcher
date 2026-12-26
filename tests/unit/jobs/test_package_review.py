"""Unit tests for the batched review primitive (`PKG-FR-BATCHED`, plan 02-02).

The decision screen's own rendering and key handling live in `test_decision_list.py`;
these tests stub it out and drive `review_items` through its interactive, non-interactive,
abort, grouping and automation-env branches — what each group is ASKED, and what its
answers become.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import fields, replace
from io import StringIO
from itertools import pairwise
from typing import Any, ClassVar, TypedDict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from prompt_toolkit.keys import Keys
from rich.console import Console

from pcswitcher.config import (  # pyright: ignore[reportPrivateUsage]
    Configuration,
    _load_schema,
)
from pcswitcher.jobs.context import JobContext
from pcswitcher.jobs.manual_deb_sync import ManualDebSyncJob
from pcswitcher.jobs.packages.decision_list import UNANSWERED
from pcswitcher.jobs.packages.items import DiffAction, DiffClass, ItemClass, ItemDiff
from pcswitcher.jobs.packages.review import (
    COLLATERAL_REVIEW_ACTION,
    PACKAGE_REVIEW_AUTOMATION_ENV,
    REPO_CONFLICT_REVIEW_ACTION,
    REPO_REMOVAL_REVIEW_ACTION,
    SKIP_NOW_WORD,
    SNIPPET_OWNERSHIP_REVIEW_ACTION,
    UNREPRODUCIBLE_FAILED_REVIEW_ACTION,
    UNREPRODUCIBLE_RETRY_REVIEW_ACTION,
    UNREPRODUCIBLE_REVIEW_ACTION,
    UNREPRODUCIBLE_UPDATE_REVIEW_ACTION,
    Decision,
    MarkSide,
    ReviewEntry,
    ReviewGroup,
    ReviewOutcome,
    ReviewPolicy,
    TerminalUIReviewer,
    ask_gate,
    policy_decision,
    review_items,
)
from pcswitcher.jobs.packages.state import SnippetBodies, VersionedSnippetBodies
from pcswitcher.jobs.packages.sync_core import SNAP_CHANGE_REVIEW_ACTION, PackagePlan
from pcswitcher.models import CommandResult, SyncAbortedByUser
from pcswitcher.orchestrator import Orchestrator
from pcswitcher.ui import TerminalUI
from tests.unit.console_capture import captured_console


class _Hosts(TypedDict):
    """`**HOSTS` as a typed unpack, so a mistyped keyword is a type error rather than a
    silent match against another parameter."""

    source_hostname: str
    target_hostname: str


# The two machine names every screen says out loud. Deliberately concrete and distinct, so
# an assertion that a message names the right one cannot pass on the other's text.
HOSTS: _Hosts = {"source_hostname": "atlas", "target_hostname": "nomad"}

# The two unreproducible entry types, told apart by the origin in the id: a package manager
# reports the version of the first, and only the second's own snippet can report the second's
# (`PKG-FR-VERSION-SNIPPET`).
PACKAGE_BACKED_ID = "unreproducible:apt-no-candidate:brscan3"
UNOWNED_PATH_ID = "unreproducible:unowned-path:/opt/az"


def _screens(decision_list: MagicMock) -> str:
    """Every question screen `decision_list` was asked to draw — title, then body — in order.
    A file a question is about is drawn on its screen, not printed to the console above it."""
    return "\n".join(f"{c.args[0]}\n{c.kwargs.get('body') or ''}" for c in decision_list.call_args_list)


def _mock_isatty(interactive: bool) -> MagicMock:
    mock_stdin = MagicMock()
    mock_stdin.isatty.return_value = interactive
    return mock_stdin


def _interactive_console() -> Console:
    """A Console that reports itself as a terminal (paired with a mocked isatty stdin)."""
    console, _ = captured_console(terminal=True)
    return console


def _non_interactive_console() -> Console:
    console, _ = captured_console()
    return console


def _entry(item_id: str, label: str = "pkg", action_label: str = "install") -> ReviewEntry:
    return ReviewEntry(item_id=item_id, label=label, action_label=action_label, detail=None)


def _fake_prompt(*, ask_return: object = None, ask_side_effect: object = None) -> MagicMock:
    """Build a fake `decision_list/questionary.select/text(...)` return value with a stubbed
    `.ask()` — the same shape every prompt type here shares.
    """
    prompt = MagicMock()
    if ask_side_effect is not None:
        prompt.ask = MagicMock(side_effect=ask_side_effect)
    else:
        prompt.ask = MagicMock(return_value=ask_return)
    return prompt


def _screen_defaults(call: Any) -> dict[str, str]:
    """What one built screen would answer if the user pressed Enter without touching it."""
    return {row.row_id: row.default for row in call.kwargs["rows"]}


def _screen_words(call: Any) -> list[str]:
    """The decision words one built screen offers, in legend order."""
    return [option.word for option in call.kwargs["options"]]


def _screen_keys(call: Any) -> list[str]:
    """The keys one built screen binds, in legend order."""
    return [option.key for option in call.kwargs["options"]]


def _unreproducible_group(entries: Sequence[ReviewEntry]) -> ReviewGroup:
    return ReviewGroup(
        manager="manual_deb",
        action=UNREPRODUCIBLE_REVIEW_ACTION,
        title="atlas has manual debs that no package manager can put on nomad",
        item_noun="manual deb",
        entries=tuple(entries),
    )


def _collateral_group(entries: Sequence[ReviewEntry]) -> ReviewGroup:
    return ReviewGroup(
        manager="apt",
        action=COLLATERAL_REVIEW_ACTION,
        title="Resolve apt manual-collateral removals",
        entries=tuple(entries),
    )


@pytest.mark.asyncio
class TestNonInteractive:
    """`PKG-FR-NO-TERMINAL`: no TTY -> prompt for nothing, skip everything once, record nothing permanent."""

    async def test_no_prompt_constructed_and_everything_skipped_once(self) -> None:
        """H160, J35, J36 — no terminal: no screen is built at all and every item comes back declined for this run."""
        console = _non_interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=ui, **HOSTS)

        decision_list.assert_not_called()
        assert outcome.was_interactive is False
        assert outcome.decisions == {"a": Decision.SKIP_ONCE}
        ui.pause.assert_not_called()
        ui.resume.assert_not_called()

    async def test_warns_naming_every_item_and_reports_groups(self) -> None:
        """H161 — `PKG-FR-LOG-DECISIONS`: a count says which items were declined to nobody."""
        console, buffer = captured_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(
                manager="apt",
                action="install",
                title="Install apt packages on nomad?",
                entries=[_entry("a"), _entry("b")],
            )
        ]
        logger = MagicMock()

        with patch.object(sys, "stdin", _mock_isatty(False)):
            await review_items(groups, console=console, ui=ui, logger=logger, **HOSTS)

        assert logger.warning.call_count == 2
        labels = [call.args[2] for call in logger.warning.call_args_list]
        assert labels == ["pkg", "pkg"]
        # The console still reports every item even though nothing was applied.
        assert "pkg" in buffer.getvalue()

    async def test_the_report_panel_ends_on_its_last_item(self) -> None:
        """A newline after the last entry renders as an empty final line inside the border."""
        console, buffer = captured_console(width=60)
        groups = [
            ReviewGroup(
                manager="apt",
                action="install",
                title="Install apt packages on nomad?",
                entries=[_entry("a"), _entry("b")],
            )
        ]

        with patch.object(sys, "stdin", _mock_isatty(False)):
            await review_items(groups, console=console, ui=MagicMock(), **HOSTS)

        lines = [line.rstrip() for line in buffer.getvalue().splitlines()]
        last_item = max(index for index, line in enumerate(lines) if "pkg" in line)
        assert lines[last_item + 1].startswith("\u2570"), lines[last_item : last_item + 3]

    async def test_a_report_line_is_the_bare_item_and_its_finding(self) -> None:
        """#226 — nothing acts on a reported condition, so the line carries no verb, and the
        version its label repeats is the one the finding attributes to each machine.
        """
        console, out = captured_console(width=100)
        group = ReviewGroup(
            manager="apt",
            action="report_only",
            title="Version differences (apt packages)",
            entries=[
                ReviewEntry(
                    item_id="apt:package:tree",
                    label="tree (2.1.1-2ubuntu3)",
                    action_label="report",
                    detail="atlas has 2.1.1-2ubuntu3.24.04.2, nomad has 2.1.1-2ubuntu3",
                )
            ],
        )
        with patch.object(sys, "stdin", _mock_isatty(False)):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        printed = out.getvalue()
        assert "tree: atlas has 2.1.1-2ubuntu3.24.04.2, nomad has 2.1.1-2ubuntu3" in printed
        assert "report tree" not in printed

    async def test_an_actionable_group_keeps_its_verb_and_version(self) -> None:
        """#226 changed the REPORT lines only: the report path a non-interactive run prints
        for a group that WOULD have acted still names the verb and the whole label.
        """
        console, out = captured_console(width=100)
        group = ReviewGroup(
            manager="apt",
            action="install",
            title="Install apt packages on nomad?",
            entries=[ReviewEntry(item_id="apt:package:sl", label="sl (5.02-1)", action_label="install")],
        )
        with patch.object(sys, "stdin", _mock_isatty(False)):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        assert "install sl (5.02-1)" in out.getvalue()


@pytest.mark.asyncio
class TestInteractive:
    """Interactive runs pause/resume the live display around the blocking prompt."""

    async def test_every_row_comes_back_with_the_decision_its_screen_returned(self) -> None:
        """H112 — every row comes back carrying the decision its screen returned for it."""
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(
                manager="apt",
                action="install",
                title="Install apt packages on nomad?",
                entries=[_entry("a"), _entry("b"), _entry("c")],
            )
        ]
        screen = _fake_prompt(ask_return={"a": "apply", "b": "skip_once", "c": "skip_always"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=ui, **HOSTS)

        decision_list.assert_called_once()
        assert outcome.was_interactive is True
        assert outcome.decisions == {
            "a": Decision.APPLY,
            "b": Decision.SKIP_ONCE,
            "c": Decision.SKIP_ALWAYS,
        }
        ui.pause.assert_called_once()
        ui.resume.assert_called_once()

    async def test_one_screen_per_group_and_no_second_pass_over_the_leftovers(self) -> None:
        """H33 — The rebuild's whole point: a group is presented once, not once to apply and
        again to promote what was left."""
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]
        screen = _fake_prompt(ask_return={"a": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=ui, **HOSTS)

        assert decision_list.call_count == 1
        assert outcome.decisions == {"a": Decision.SKIP_ONCE}

    async def test_an_interactive_group_prints_no_panel_above_its_screen(self) -> None:
        """The screen lists the items itself; a panel above it said everything twice."""
        console, buffer = captured_console(terminal=True)
        ui = MagicMock()
        groups = [
            ReviewGroup(
                manager="apt",
                action="install",
                title="Install apt packages on nomad?",
                entries=[_entry("a", label="cmatrix (2.0-6)")],
            )
        ]
        screen = _fake_prompt(ask_return={"a": "apply"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            await review_items(groups, console=console, ui=ui, **HOSTS)

        printed = buffer.getvalue()
        assert "cmatrix (2.0-6)" not in printed
        assert "Install packages" not in printed

    async def test_ui_resumed_when_prompt_raises(self) -> None:
        """H156 — a raising screen still hands the live display back, from the `finally`."""
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]
        prompt = _fake_prompt(ask_side_effect=KeyboardInterrupt)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt),
            pytest.raises(KeyboardInterrupt),
        ):
            await review_items(groups, console=console, ui=ui, **HOSTS)

        ui.pause.assert_called_once()
        ui.resume.assert_called_once()

    async def test_ctrl_c_at_a_decision_screen_aborts_the_entire_sync(self) -> None:
        """H148 — Decision 10: Ctrl-C / EOF at a decision screen means the user wants to abort the
        whole sync, not silently skip the rest of the review."""
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(
                manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")]
            ),
            ReviewGroup(manager="snap", action="install", title="Install snaps on nomad?", entries=[_entry("b")]),
        ]
        aborted = _fake_prompt(ask_return=None)
        later = _fake_prompt(ask_return={"b": "apply"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch(
                "pcswitcher.jobs.packages.review.decision_list",
                side_effect=[aborted, later],
            ) as decision_list,
            pytest.raises(SyncAbortedByUser),
        ):
            await review_items(groups, console=console, ui=ui, **HOSTS)

        # Only the first group's screen is ever constructed; the second is never reached.
        decision_list.assert_called_once()
        # The live display is always handed back, even on abort.
        ui.resume.assert_called_once()

    async def test_install_rows_start_applied_and_removal_rows_start_skipped(self) -> None:
        """H98, H102 — install rows open at the act; removal rows open declined."""
        console = _interactive_console()
        ui = MagicMock()
        install_group = ReviewGroup(
            manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")]
        )
        removal_group = ReviewGroup(
            manager="apt",
            action="remove",
            title="Remove apt packages from nomad?",
            entries=[_entry("b", action_label="remove")],
        )
        prompt = _fake_prompt(ask_side_effect=[{"a": "apply"}, {"b": "skip_once"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            await review_items([install_group, removal_group], console=console, ui=ui, **HOSTS)

        assert _screen_defaults(decision_list.call_args_list[0]) == {"a": Decision.APPLY}
        assert _screen_defaults(decision_list.call_args_list[1]) == {"b": Decision.SKIP_ONCE}

    async def test_a_change_that_overwrites_what_the_user_wrote_starts_skipped(self) -> None:
        """H103, H104 — `PKG-FR-HARMLESS-DEFAULT`: an `/etc/apt/apt.conf.d` file the target already holds
        is the user's own work, and confirming the screen unread must not replace it. A snap
        moved to another revision starts applied on the same action — converging software
        the user asked for overwrites nothing they authored.
        """
        console = _interactive_console()
        ui = MagicMock()
        config_group = ReviewGroup(
            manager="apt",
            action="change",
            title="Update apt configuration files on nomad?",
            entries=[_entry("cfg", action_label="update")],
            overwrites_authored_content=True,
        )
        snap_group = ReviewGroup(
            manager="snap",
            action="change",
            title="Align snap versions on nomad?",
            entries=[_entry("snp", action_label="change")],
        )
        prompt = _fake_prompt(ask_side_effect=[{"cfg": "skip_once"}, {"snp": "apply"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            await review_items([config_group, snap_group], console=console, ui=ui, **HOSTS)

        assert _screen_defaults(decision_list.call_args_list[0]) == {"cfg": Decision.SKIP_ONCE}
        assert _screen_defaults(decision_list.call_args_list[1]) == {"snp": Decision.APPLY}

    async def test_the_permanent_answer_says_the_user_will_not_be_asked_again(self) -> None:
        """H64, H87, H88, H89, H90 — `PKG-FR-EFFECT-NOT-MECHANISM`: what the mark stops pc-switcher doing is machinery.
        What it costs to choose is never being asked about the item again, and the two skips
        read as one set — the same act clause, then the duration.
        """
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(
                manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")]
            ),
            ReviewGroup(
                manager="apt",
                action="remove",
                title="Remove apt packages from nomad?",
                entries=[_entry("b", action_label="remove")],
            ),
            ReviewGroup(
                manager="apt",
                action="change",
                title="Update apt configuration files on nomad?",
                entries=[_entry("c", action_label="update")],
                overwrites_authored_content=True,
            ),
        ]
        prompt = _fake_prompt(ask_side_effect=[{"a": "apply"}, {"b": "skip_once"}, {"c": "skip_once"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            await review_items(groups, console=console, ui=ui, **HOSTS)

        install_hints = [option.hint for option in decision_list.call_args_list[0].kwargs["options"]]
        removal_hints = [option.hint for option in decision_list.call_args_list[1].kwargs["options"]]
        change_hints = [option.hint for option in decision_list.call_args_list[2].kwargs["options"]]
        assert install_hints[1:] == [
            "do not install on nomad for now; will be asked again next sync",
            "do not install on nomad for good; it is atlas's own, and will not be asked again",
        ]
        assert removal_hints[1:] == [
            "keep on nomad for now; will be asked again next sync",
            "keep on nomad for good; it is nomad's own, and will not be asked again",
        ]
        # A change is the one direction whose item is on BOTH machines: the mark lands on
        # the machine that keeps its own version, which is the target.
        assert change_hints[1:] == [
            "do not update on nomad for now; will be asked again next sync",
            "do not update on nomad for good; it is nomad's own, and will not be asked again",
        ]
        assert not any("pc-switcher" in hint for hint in install_hints + removal_hints + change_hints)

    async def test_no_group_mixes_install_and_removal_entries_in_one_prompt(self) -> None:
        """H97 — Removals never share a screen with installs (`PKG-FR-SKIP-ONCE`/`PKG-FR-BATCHED`)."""
        console = _interactive_console()
        ui = MagicMock()
        install_group = ReviewGroup(
            manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a"), _entry("c")]
        )
        removal_group = ReviewGroup(
            manager="apt",
            action="remove",
            title="Remove apt packages from nomad?",
            entries=[_entry("b", action_label="remove")],
        )
        change_group = ReviewGroup(
            manager="snap", action="change", title="Change snap channels", entries=[_entry("d", action_label="change")]
        )
        prompt = _fake_prompt(
            ask_side_effect=[
                {"a": "apply", "c": "apply"},
                {"b": "skip_once"},
                {"d": "apply"},
            ]
        )

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            outcome = await review_items([install_group, removal_group, change_group], console=console, ui=ui, **HOSTS)

        assert decision_list.call_count == 3
        for call in decision_list.call_args_list:
            values = {row.row_id for row in call.kwargs["rows"]}
            assert values in ({"a", "c"}, {"b"}, {"d"})
        assert set(outcome.decisions) == {"a", "b", "c", "d"}

    async def test_removal_group_title_names_concrete_verb(self) -> None:
        """H83, H99 — a removal group's title says the deletion verb, so the screen says what it deletes."""
        group = ReviewGroup(
            manager="apt",
            action="remove",
            title="Remove apt packages from nomad?",
            entries=[_entry("a", action_label="remove")],
        )
        console = _interactive_console()
        ui = MagicMock()
        prompt = _fake_prompt(ask_return={"a": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        message = decision_list.call_args.args[0]
        assert message == "Remove apt packages from nomad?"
        assert message != "Apply"

    async def test_a_row_does_not_repeat_the_verb_its_group_title_already_names(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        group = ReviewGroup(
            manager="apt",
            action="remove",
            title="Remove apt packages from nomad?",
            entries=[_entry("a", label="fortunes-min", action_label="remove")],
        )
        prompt = _fake_prompt(ask_return={"a": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        row = decision_list.call_args.kwargs["rows"][0]
        assert row.label == "fortunes-min"
        assert row.prefix is None
        # The verb still names the act ANSWER — it is the decision column's word.
        assert decision_list.call_args.kwargs["options"][0].word == "remove"

    async def test_every_removal_direction_still_offers_the_permanent_answer(self) -> None:
        """H82, H106 — "Starts at skip-once" and "is offered permanence" are two independent properties
        of a group (`_REMOVAL_ACTIONS` vs `_PROMOTABLE_ACTIONS`), and `PKG-FR-SKIP-ONCE` makes them
        differ for the two-answer screens. Every ordinary removal direction keeps both.
        """
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action=action, title=f"{action} things", entries=[_entry(action)])
            for action in ("remove", "delete", "disable")
        ]
        prompt = _fake_prompt(ask_side_effect=[{action: "skip_always"} for action in ("remove", "delete", "disable")])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=ui, **HOSTS)

        for call in decision_list.call_args_list:
            # A removal screen keeps what the machine has; "always skip" said neither
            # what happened nor to which machine.
            assert "keep for good" in _screen_words(call)
            assert _screen_defaults(call) == dict.fromkeys(_screen_defaults(call), Decision.SKIP_ONCE)
        assert outcome.decisions == dict.fromkeys(("remove", "delete", "disable"), Decision.SKIP_ALWAYS)

    async def test_repo_removal_starts_skipped_and_is_never_offered_permanence(self) -> None:
        """H100, H107, H136 — The two-answer screen (`PKG-FR-SKIP-ONCE`). It is a removal direction, so it starts at
        skip-once like any other; it is NOT promotable, so the permanent answer is absent
        from its options and `SKIP_ALWAYS` is unreachable — which is what "no registry entry"
        means at this layer.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = ReviewGroup(
            manager="apt",
            action=REPO_REMOVAL_REVIEW_ACTION,
            title="Delete apt repositories from nomad?",
            entries=[_entry("apt:source:vendor.list", action_label="delete repository")],
        )
        prompt = _fake_prompt(ask_return={"apt:source:vendor.list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert _screen_defaults(decision_list.call_args) == {"apt:source:vendor.list": Decision.SKIP_ONCE}
        assert _screen_words(decision_list.call_args) == ["delete repository", "skip now"]
        assert outcome.decisions == {"apt:source:vendor.list": Decision.SKIP_ONCE}

    async def test_a_report_only_group_is_printed_and_asks_nothing(self) -> None:
        """H67, H111, H142, J6 — Ruled by the user: both answers it used to offer changed nothing on either
        machine and recorded nothing, so the condition came back next sync whichever was
        chosen. A report is printed and the review moves on.
        """
        console, out = captured_console(terminal=True)
        ui = MagicMock()
        group = ReviewGroup(
            manager="apt",
            action="report_only",
            title="Report apt packages",
            entries=[_entry("apt:package:tree", action_label="report")],
        )
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        decision_list.assert_not_called()
        printed = out.getvalue()
        assert "Report apt packages" in printed and "pkg" in printed
        assert "Nothing on nomad changes" in printed
        assert outcome.decisions == {"apt:package:tree": Decision.SKIP_ONCE}


@pytest.mark.asyncio
class TestTheLiveDisplayIsHandedOverOnlyForAQuestion:
    """#279 — `ui.pause()` costs one frame in the scrollback (status line, every progress
    bar, the whole Recent Logs panel), left there on purpose as the context a question is
    answered in. A review that asks nothing needs no such frame; with seven package jobs
    enabled, a run with one question between them printed seven.
    """

    @staticmethod
    def _report_group() -> ReviewGroup:
        return ReviewGroup(
            manager="snap",
            action="report_only",
            title="Version differences (snaps)",
            entries=[_entry("snap:vlc", label="vlc", action_label="report")],
        )

    async def test_an_empty_review_hands_the_display_over_to_nothing(self) -> None:
        """H261."""
        console = _interactive_console()
        ui = MagicMock()

        with patch.object(sys, "stdin", _mock_isatty(True)):
            outcome = await review_items([], console=console, ui=ui, **HOSTS)

        ui.pause.assert_not_called()
        ui.resume.assert_not_called()
        assert outcome.was_interactive is True

    async def test_a_review_of_report_only_groups_prints_them_without_pausing(self) -> None:
        """H261 — a report needs printing, not the live region: nothing blocks on input."""
        console, out = captured_console(terminal=True)
        ui = MagicMock()

        with patch.object(sys, "stdin", _mock_isatty(True)):
            outcome = await review_items([self._report_group()], console=console, ui=ui, **HOSTS)

        ui.pause.assert_not_called()
        ui.resume.assert_not_called()
        printed = out.getvalue()
        assert "Version differences (snaps)" in printed
        assert "vlc" in printed
        assert outcome.decisions == {"snap:vlc": Decision.SKIP_ONCE}

    async def test_a_review_holding_one_question_still_pauses_once(self) -> None:
        """H262 — the frame above a prompt is deliberate and stays: one group asking makes
        the whole review a paused one, report-only neighbours included."""
        console = _interactive_console()
        ui = MagicMock()
        asked = ReviewGroup(
            manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")]
        )
        screen = _fake_prompt(ask_return={"a": "apply"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            await review_items([self._report_group(), asked], console=console, ui=ui, **HOSTS)

        ui.pause.assert_called_once()
        ui.resume.assert_called_once()

    async def test_a_report_only_review_renders_its_panels_while_the_live_display_runs(self) -> None:
        """H263 — the half most likely to render wrong: unpaused, the panel is printed THROUGH a
        running Rich `Live`, which has to place it above its own region rather than let the
        next refresh overwrite it.

        A plain `StringIO` rather than `captured_console`: a real `Live` on a terminal
        console emits cursor-control escapes, which that buffer refuses by design.
        """
        output = StringIO()
        console = Console(file=output, force_terminal=True, width=120, color_system=None, highlight=False)
        ui = TerminalUI(console=console, max_log_lines=5)
        ui.start()
        try:
            with patch.object(sys, "stdin", _mock_isatty(True)):
                await review_items([self._report_group()], console=console, ui=ui, **HOSTS)
        finally:
            ui.stop()

        printed = output.getvalue()
        assert "Version differences (snaps)" in printed
        assert "Nothing on nomad changes for these." in printed


@pytest.mark.asyncio
class TestTerminalUIReviewer:
    """`TerminalUIReviewer` is a thin adapter: it forwards to `review_items` with the
    console, ui, logger and review policy it was constructed with, and returns the outcome
    unchanged.
    """

    async def test_review_forwards_console_ui_logger_and_returns_outcome_unchanged(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        logger = MagicMock()
        reviewer = TerminalUIReviewer(console, ui, logger=logger, **HOSTS)
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]
        sentinel_outcome = ReviewOutcome(decisions={"a": Decision.APPLY}, was_interactive=True)

        with patch(
            "pcswitcher.jobs.packages.review.review_items",
            AsyncMock(return_value=sentinel_outcome),
        ) as review_mock:
            result = await reviewer.review(groups)

        assert result is sentinel_outcome
        review_mock.assert_awaited_once_with(groups, console=console, ui=ui, logger=logger, policy=None, **HOSTS)

    async def test_the_policy_it_was_built_with_reaches_every_review(self) -> None:
        """H218 — one object answers every review this adapter serves, whichever job or
        round asks."""
        console = _interactive_console()
        policy = ReviewPolicy(apply_installs=True)
        reviewer = TerminalUIReviewer(console, MagicMock(), policy=policy, **HOSTS)
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]

        with patch(
            "pcswitcher.jobs.packages.review.review_items",
            AsyncMock(return_value=ReviewOutcome(decisions={}, was_interactive=True)),
        ) as review_mock:
            await reviewer.review(groups)
            await reviewer.review(groups)

        assert [call.kwargs["policy"] for call in review_mock.await_args_list] == [policy, policy]

    async def test_pause_and_resume_both_run_when_the_underlying_prompt_raises(self) -> None:
        """H156 — The adapter keeps `review_items`'s pause/resume `finally`: even when the
        blocking prompt raises, the live display is handed back.
        """
        console = _interactive_console()
        ui = MagicMock()
        reviewer = TerminalUIReviewer(console, ui, **HOSTS)
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]
        prompt = _fake_prompt(ask_side_effect=KeyboardInterrupt)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt),
            pytest.raises(KeyboardInterrupt),
        ):
            await reviewer.review(groups)

        ui.pause.assert_called_once()
        ui.resume.assert_called_once()


@pytest.mark.asyncio
class TestAskGate:
    """`ask_gate` asks about the MACHINE, not an item: two answers, no automation hook, and
    a `None` the caller owns when there is no TTY (`PKG-FR-DISTRO-FILES`).
    """

    @staticmethod
    def _ask(prompt: MagicMock, *, console: Console | None = None, ui: MagicMock | None = None) -> Any:
        return ask_gate(
            title="Ubuntu Pro attachment required on the target",
            message="body",
            proceed_label="re-check and continue",
            stop_label="skip apt_sync",
            console=console if console is not None else _interactive_console(),
            ui=ui if ui is not None else MagicMock(),
        )

    async def test_the_two_answers_come_back_as_true_and_false(self) -> None:
        for selected, expected in ((True, True), (False, False)):
            with (
                patch.object(sys, "stdin", _mock_isatty(True)),
                patch(
                    "pcswitcher.jobs.packages.review.prompt_navigation.select",
                    return_value=_fake_prompt(ask_return=selected),
                ),
            ):
                assert await self._ask(MagicMock()) is expected

    async def test_exactly_two_choices_are_offered_with_the_captions_the_caller_gave(self) -> None:
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch(
                "pcswitcher.jobs.packages.review.prompt_navigation.select",
                return_value=_fake_prompt(ask_return=True),
            ) as select,
        ):
            await self._ask(MagicMock())

        choices = select.call_args.kwargs["choices"]
        assert [choice.title for choice in choices] == ["re-check and continue", "skip apt_sync"]

    async def test_no_tty_answers_none_without_constructing_a_prompt(self) -> None:
        """J43."""
        ui = MagicMock()
        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.prompt_navigation.select") as select,
        ):
            answer = await self._ask(MagicMock(), console=_non_interactive_console(), ui=ui)

        assert answer is None
        select.assert_not_called()
        ui.pause.assert_not_called()

    async def test_the_automation_env_hook_cannot_answer_a_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """H172 — Deliberate negative control: the review's scripted-answer hook must NOT reach
        here — no environment value can stand in for going and attaching the other machine.
        """
        monkeypatch.setenv(PACKAGE_REVIEW_AUTOMATION_ENV, "all")
        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.prompt_navigation.select") as select,
        ):
            assert await self._ask(MagicMock(), console=_non_interactive_console()) is None
        select.assert_not_called()

    async def test_ctrl_c_aborts_the_whole_sync_and_hands_the_display_back(self) -> None:
        """H154 — Ctrl-C at a machine gate ends the sync and hands the live display back."""
        ui = MagicMock()
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch(
                "pcswitcher.jobs.packages.review.prompt_navigation.select",
                return_value=_fake_prompt(ask_return=None),
            ),
            pytest.raises(SyncAbortedByUser),
        ):
            await self._ask(MagicMock(), ui=ui)

        ui.pause.assert_called_once()
        ui.resume.assert_called_once()

    async def test_the_message_is_rendered_as_text_not_markup(self) -> None:
        """T-02-02: a bracketed token in the body must reach the console verbatim rather
        than being parsed as a Rich style.
        """
        console, buffer = captured_console(terminal=True)
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch(
                "pcswitcher.jobs.packages.review.prompt_navigation.select",
                return_value=_fake_prompt(ask_return=True),
            ),
        ):
            await ask_gate(
                title="gate",
                message="run [sudo pro attach] first",
                proceed_label="yes",
                stop_label="no",
                console=console,
                ui=MagicMock(),
            )

        assert "[sudo pro attach]" in buffer.getvalue()

    async def test_the_terminal_reviewer_forwards_its_console_ui_and_logger(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        logger = MagicMock()
        reviewer = TerminalUIReviewer(console, ui, logger=logger, **HOSTS)

        with patch("pcswitcher.jobs.packages.review.ask_gate", AsyncMock(return_value=True)) as gate:
            assert await reviewer.ask_gate(title="t", message="m", proceed_label="p", stop_label="s") is True

        gate.assert_awaited_once_with(
            title="t", message="m", proceed_label="p", stop_label="s", console=console, ui=ui, logger=logger
        )


@pytest.mark.asyncio
class TestBlockingPromptOffLoop:
    """ADR-005: the blocking `.ask()` call must not block the event loop."""

    async def test_synchronous_sleep_in_ask_does_not_block_loop(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]

        def _blocking_ask() -> dict[str, str]:
            time.sleep(0.2)
            return {"a": "apply"}

        prompt = MagicMock()
        prompt.ask = _blocking_ask

        ticks = 0

        async def _ticker() -> None:
            nonlocal ticks
            for _ in range(10):
                await asyncio.sleep(0.02)
                ticks += 1

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt),
        ):
            ticker_task = asyncio.create_task(_ticker())
            await review_items(groups, console=console, ui=ui, **HOSTS)
            await ticker_task

        # If .ask() had run on the event loop, the ticker could not have advanced at all
        # during the 0.2s sleep; it must have made meaningful progress concurrently.
        assert ticks > 0


def _group(action: str, *, item_id: str = "a", overwrites_authored_content: bool = False) -> ReviewGroup:
    """One group of one entry, carrying only the two fields the policy classifies on."""
    return ReviewGroup(
        manager="apt",
        action=action,
        title=f"{action.capitalize()} apt packages",
        entries=(_entry(item_id, action_label=action),),
        overwrites_authored_content=overwrites_authored_content,
    )


_INSTALLS_ONLY = ReviewPolicy(apply_installs=True)
_REMOVALS_ONLY = ReviewPolicy(apply_removals=True)
_BOTH = ReviewPolicy(apply_installs=True, apply_removals=True)


class TestWhichGroupsAFlagAnswers:
    """#245: each flag answers one direction, named by the group's own action."""

    @pytest.mark.parametrize("action", ["install", "add", "enable", "change", SNAP_CHANGE_REVIEW_ACTION])
    def test_the_install_flag_answers_every_adding_direction(self, action: str) -> None:
        """H219, H223, H224 — installs, additions, enables and a convergence to the source's
        version or channel are all one direction, and one flag answers them.
        """
        assert policy_decision(_group(action), _INSTALLS_ONLY) is Decision.APPLY
        assert policy_decision(_group(action), _REMOVALS_ONLY) is None

    @pytest.mark.parametrize(
        "action", ["remove", "delete", "disable", REPO_REMOVAL_REVIEW_ACTION, COLLATERAL_REVIEW_ACTION]
    )
    def test_the_removal_flag_answers_every_taking_away_direction(self, action: str) -> None:
        """H221, H225, H226 — removals, deletions, disables, a repository or pin deletion and
        the loss of a protected package are one direction, and the other flag answers them.
        """
        assert policy_decision(_group(action), _REMOVALS_ONLY) is Decision.APPLY
        assert policy_decision(_group(action), _INSTALLS_ONLY) is None

    def test_both_flags_answer_both_directions(self) -> None:
        """H222 — passing both replicates the whole of one machine's package state."""
        assert policy_decision(_group("install"), _BOTH) is Decision.APPLY
        assert policy_decision(_group("remove"), _BOTH) is Decision.APPLY

    @pytest.mark.parametrize(
        "action", [REPO_CONFLICT_REVIEW_ACTION, UNREPRODUCIBLE_REVIEW_ACTION, SNIPPET_OWNERSHIP_REVIEW_ACTION]
    )
    def test_no_flag_answers_a_question_the_source_cannot_settle(self, action: str) -> None:
        """H227, H229, G202 — a repository conflict moves where machine-specific software
        comes from, an unreproducible item's answer is an authored snippet, and who installed
        a package is a fact about the past the source's current state cannot settle — which
        is why it is asked at all. No flag answers any of them.
        """
        assert policy_decision(_group(action), _BOTH) is None

    def test_no_flag_overwrites_content_the_other_machine_authored(self) -> None:
        """H228 — an `/etc/apt/apt.conf.d` file already there states how that machine's own
        apt behaves, so the flag that answers changes does not answer this one.
        """
        assert policy_decision(_group("change", overwrites_authored_content=True), _BOTH) is None

    def test_a_reported_finding_is_answered_by_nobody(self) -> None:
        """H230 — report-only converges in neither direction, so there is nothing for a flag
        to answer."""
        assert policy_decision(_group("report_only"), _BOTH) is None

    def test_no_flag_answers_anything_when_none_was_passed(self) -> None:
        """H232 — with no flag in force every group is left to be asked about."""
        for action in ("install", "remove", COLLATERAL_REVIEW_ACTION):
            assert policy_decision(_group(action), ReviewPolicy()) is None


@pytest.mark.asyncio
class TestTheCommandLineAnswersAReview:
    """#245: a flag answers its own groups before anyone is asked, and changes nothing about
    the groups it does not answer."""

    async def test_an_answered_group_is_applied_and_never_put_to_anyone(self) -> None:
        """H219, H231 — with no terminal the install group comes back applied rather than
        declined, no screen is built, and a removal group's own skip-once start is no
        obstacle to the flag that answers it.
        """
        console = _non_interactive_console()
        groups = [_group("install", item_id="i"), _group("remove", item_id="r")]

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=MagicMock(), policy=_BOTH, **HOSTS)

        decision_list.assert_not_called()
        assert outcome.decisions == {"i": Decision.APPLY, "r": Decision.APPLY}

    async def test_an_unanswered_group_is_still_named_and_skipped_for_this_run(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """H220 — one flag leaves the other direction exactly where a run with no terminal
        leaves it: declined for this run, and named in a warning."""
        console = _non_interactive_console()
        groups = [_group("install", item_id="i"), _group("remove", item_id="r")]

        with caplog.at_level(logging.WARNING), patch.object(sys, "stdin", _mock_isatty(False)):
            outcome = await review_items(groups, console=console, ui=MagicMock(), policy=_INSTALLS_ONLY, **HOSTS)

        assert outcome.decisions == {"i": Decision.APPLY, "r": Decision.SKIP_ONCE}
        assert any("not asked, declined for this run" in record.message for record in caplog.records)

    async def test_a_terminal_still_gets_asked_about_what_no_flag_answers(self) -> None:
        """H237 — the flag suppresses its own groups' screens and nothing else: the user is
        still asked about the rest."""
        console = _interactive_console()
        prompt = _fake_prompt(ask_return={"c": Decision.SKIP_ONCE.value})
        groups = [_group("install", item_id="i"), _group(REPO_CONFLICT_REVIEW_ACTION, item_id="c")]

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=MagicMock(), policy=_INSTALLS_ONLY, **HOSTS)

        assert [call.kwargs["rows"][0].row_id for call in decision_list.call_args_list] == ["c"]
        assert outcome.decisions == {"i": Decision.APPLY, "c": Decision.SKIP_ONCE}

    async def test_a_flag_never_answers_permanently(self) -> None:
        """H233 — no answer a flag gives is the permanent one: a machine-specific mark is the
        user's own statement about one machine, and an unattended run may not make one.
        """
        console = _non_interactive_console()
        groups = [_group(action, item_id=action) for action in ("install", "remove", COLLATERAL_REVIEW_ACTION)]

        with patch.object(sys, "stdin", _mock_isatty(False)):
            outcome = await review_items(groups, console=console, ui=MagicMock(), policy=_BOTH, **HOSTS)

        assert Decision.SKIP_ALWAYS not in outcome.decisions.values()
        assert outcome.was_interactive is False

    async def test_the_log_says_the_command_line_answered_and_names_the_flags(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """H238 — the per-item decision lines read the same whoever answered, so one line
        says nobody was asked and which flag stood in."""
        console = _non_interactive_console()

        with caplog.at_level(logging.INFO), patch.object(sys, "stdin", _mock_isatty(False)):
            await review_items([_group("install")], console=console, ui=MagicMock(), policy=_INSTALLS_ONLY, **HOSTS)

        answered = [r.message for r in caplog.records if "answered by the command line" in r.message]
        assert answered and "--apply-package-installs" in answered[0]
        assert "--apply-package-removals" not in answered[0]

    async def test_a_review_with_no_flag_takes_the_path_it_always_did(self) -> None:
        """H232 — a run without the flags is the run that existed before them: every item is
        put to the user."""
        console = _interactive_console()
        prompt = _fake_prompt(ask_return={"a": Decision.APPLY.value})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=prompt) as decision_list,
        ):
            await review_items([_group("install")], console=console, ui=MagicMock(), policy=ReviewPolicy(), **HOSTS)

        decision_list.assert_called_once()


class TestAutomationEnv:
    """`PKG-FR-NO-TERMINAL`: the hidden env var answers a review without a TTY, for integration tests only."""

    @pytest.mark.asyncio
    async def test_automation_env_returns_mapped_decisions_without_prompting(self) -> None:
        """H164, H165, H173, J48 — mapped ids get their value, an unmapped one falls to a decline for
        this run, and no screen is built for either.
        """
        console = _non_interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(
                manager="apt",
                action="install",
                title="Install apt packages on nomad?",
                entries=[_entry("a"), _entry("b")],
            )
        ]
        env = {PACKAGE_REVIEW_AUTOMATION_ENV: json.dumps({"a": "apply"})}

        with (
            patch.dict("os.environ", env),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=ui, **HOSTS)

        decision_list.assert_not_called()
        ui.pause.assert_not_called()
        # `b` is absent from the map and falls to a decline for this run.
        assert outcome.decisions == {"a": Decision.APPLY, "b": Decision.SKIP_ONCE}

    @pytest.mark.asyncio
    async def test_the_variable_answers_a_review_on_a_terminal_too(self) -> None:
        """H173 — the hook is read before the interactivity test, so a run WITH a terminal
        is answered from the map just as silently: no screen, and the live display is never
        paused. The accepted cost of a hook that exists for the integration suite.
        """
        console = _interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch.dict("os.environ", {PACKAGE_REVIEW_AUTOMATION_ENV: json.dumps({"a": "apply"})}),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items(groups, console=console, ui=ui, **HOSTS)

        decision_list.assert_not_called()
        ui.pause.assert_not_called()
        ui.resume.assert_not_called()
        assert outcome.decisions == {"a": Decision.APPLY}
        assert outcome.was_interactive is True

    @pytest.mark.asyncio
    async def test_malformed_automation_json_fails_loudly_and_prompts_nothing(self) -> None:
        """H168 — pins the ACTUAL behaviour: `_decisions_from_automation` hands the raw
        value straight to `json.loads` (review.py:230), so malformed JSON surfaces as
        `json.JSONDecodeError` out of `review_items`.

        A loud failure is the acceptable outcome here: the variable is a hidden, test-only
        hook (`PKG-FR-NO-TERMINAL`), so the only ways to get it wrong are a broken test harness or a user
        who found it and mis-set it — both of which must stop the run rather than silently
        degrade into prompting (a TTY-less integration run would then hang or skip
        everything) or into applying a half-parsed decision map.
        """
        console = _non_interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]

        with (
            patch.dict("os.environ", {PACKAGE_REVIEW_AUTOMATION_ENV: "{not json"}),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
            pytest.raises(json.JSONDecodeError),
        ):
            await review_items(groups, console=console, ui=ui, **HOSTS)

        # Nothing was prompted, and the live display was never touched: the automation
        # branch fails before `ui.pause()`, so there is no paused UI left behind.
        decision_list.assert_not_called()
        ui.pause.assert_not_called()
        ui.resume.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_decision_value_in_automation_json_fails_loudly(self) -> None:
        """H169 — Same contract for well-formed JSON naming a decision that does not exist: the
        `Decision(...)` lookup raises `ValueError` rather than defaulting to a skip.
        """
        console = _non_interactive_console()
        ui = MagicMock()
        groups = [
            ReviewGroup(manager="apt", action="install", title="Install apt packages on nomad?", entries=[_entry("a")])
        ]

        with (
            patch.dict("os.environ", {PACKAGE_REVIEW_AUTOMATION_ENV: json.dumps({"a": "apply_everything"})}),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
            pytest.raises(ValueError, match="apply_everything"),
        ):
            await review_items(groups, console=console, ui=ui, **HOSTS)

        decision_list.assert_not_called()

    def test_env_var_not_mentioned_in_cli_help(self) -> None:
        """H170 — a hidden hook stays hidden: nothing in `sync --help` names it."""
        result = subprocess.run(
            ["uv", "run", "pc-switcher", "sync", "--help"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert PACKAGE_REVIEW_AUTOMATION_ENV not in result.stdout
        assert PACKAGE_REVIEW_AUTOMATION_ENV not in result.stderr

    def test_no_configuration_key_stands_in_for_an_answer(self) -> None:
        """H163, H171 — `PKG-NG-UNATTENDED`: consent is given at the review or not at all,
        so there is no standing-answers key. Asserted as an absence in both places a key
        would have to exist: the schema the config file is validated against, and the
        parsed `Configuration`'s own fields.

        The env var is the only thing that can answer a review, and it is deliberately not
        configurable — a config key would make unattended package syncs a supported mode.
        """
        schema = yaml.safe_dump(_load_schema())
        assert PACKAGE_REVIEW_AUTOMATION_ENV not in schema
        assert PACKAGE_REVIEW_AUTOMATION_ENV.lower() not in schema

        field_names = {f.name for f in fields(Configuration)}
        assert PACKAGE_REVIEW_AUTOMATION_ENV.lower() not in field_names
        # Nor anything else that would read as an answer given ahead of the review.
        assert not [name for name in field_names if "decision" in name or "review" in name or "answer" in name]


@pytest.mark.asyncio
class TestUnreproducibleGroupResolution:
    """`PKG-FR-MANUAL-RESOLUTION`: an `UNREPRODUCIBLE_REVIEW_ACTION` group gets the three-way per-entry
    resolution flow (add a snippet / record machine-specific / skip for now), never a
    checkbox tick.
    """

    @staticmethod
    async def _captured(body: str, item_id: str = PACKAGE_BACKED_ID) -> SnippetBodies:
        """What `review_items` hands back when the user submits `body` at every editor this
        item opens — one for a package-backed kind, two for an unowned path
        (`PKG-FR-VERSION-SNIPPET`)."""
        group = _unreproducible_group([_entry(item_id, label="brscan3")])
        screen = _fake_prompt(ask_return={item_id: "add_snippet"})
        text_prompt = _fake_prompt(ask_return=body)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt),
        ):
            outcome = await review_items([group], console=_interactive_console(), ui=MagicMock(), **HOSTS)

        assert item_id not in outcome.unresolved
        return outcome.snippets[item_id]

    async def test_add_snippet_choice_captures_the_body_the_user_wrote(self) -> None:
        """G31, G182 — everything between the first and last thing typed is kept: blank lines,
        indentation, and the order of the commands. A package-backed kind records the install
        body alone.
        """
        body = "sudo dpkg --install /tmp/x.deb\n\n  sudo apt-get install --fix-broken --assume-yes"

        assert await self._captured(body) == SnippetBodies(install_body=body)

    async def test_an_unowned_path_records_both_bodies(self) -> None:
        """G182 — the one kind with no package manager to ask records the version body too."""
        body = "sudo /opt/az/install.sh"

        captured = await self._captured(body, item_id=UNOWNED_PATH_ID)

        assert captured == VersionedSnippetBodies(install_body=body, version_body=body)

    async def test_the_whitespace_around_the_body_is_dropped_at_capture(self) -> None:
        """#237 — the editor's own trailing newlines are not part of the command, and a body
        carrying them lands in the registry YAML as a block padded with empty lines. Stripped
        here, so the stored bytes and the replayed bytes are one string.
        """
        stripped = "sudo dpkg --install /tmp/x.deb"

        assert await self._captured("\n\n  sudo dpkg --install /tmp/x.deb  \n\n") == SnippetBodies(
            install_body=stripped
        )

    @staticmethod
    async def _editor_screens(
        item_id: str = UNOWNED_PATH_ID, body: str = "sudo dpkg --install /tmp/x.deb"
    ) -> tuple[list[Any], str]:
        """Run one snippet capture and return one call record per editor it opened, plus the
        scrollback.

        How many editors is the item's own business (`PKG-FR-VERSION-SNIPPET`), which is what
        the caller asserts on; each record carries the message and the keyword arguments the
        editor was built with.
        """
        console, sink = captured_console(terminal=True)
        group = _unreproducible_group([_entry(item_id, label="brscan3")])
        screen = _fake_prompt(ask_return={item_id: "add_snippet"})
        text_prompt = _fake_prompt(ask_return=body)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt) as text,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        return text.call_args_list, sink.getvalue()

    async def test_the_authoring_warning_is_on_the_editors_own_screen(self) -> None:
        """G61, G183 — the user is warned while they can still act on it. A snippet that asks a
        question does not fail on nomad, it HANGS there with nobody to answer, so the
        warning is worth nothing once the body is written: it rides on the editor's own
        prompt, which is on screen from the moment the editor opens.

        The worked shape is asserted too — telling someone their command must not prompt
        without showing them what that looks like leaves them to discover
        `DEBIAN_FRONTEND` as a stuck sync.
        """
        editors, _scrollback = await self._editor_screens()
        install_open, version_open = (call.kwargs["instruction"] for call in editors)

        assert "nomad" in install_open
        assert "nobody watching" in install_open
        assert "asks a question" in install_open
        assert "hangs the" in install_open
        assert "DEBIAN_FRONTEND=noninteractive" in install_open
        assert "Ctrl-D to finish" in install_open
        # The install-or-update contract is stated where the body is written (`PKG-FR-VERSION-SNIPPET`).
        assert "OLDER version" in install_open
        # The second editor states the one obligation pc-switcher cannot check for the
        # author: it runs on both machines, every sync, and must change nothing.
        assert "atlas" in version_open
        assert "nomad" in version_open
        assert "must change nothing" in version_open

    async def test_the_answered_editor_keeps_only_the_question_and_the_body(self) -> None:
        """G61, G191 — every other review screen collapses to its title and the answer once
        answered. This one keeps neither the authoring note nor questionary's `(Ctrl-D to
        finish)` marker: the editor is erased whole when it closes, and the review prints the
        title and the body itself. That printing is also what takes the body out of the narrow
        column questionary echoes an answer into.
        """
        editors, scrollback = await self._editor_screens()

        assert [call.kwargs["erase_when_done"] for call in editors] == [True, True]
        assert "nobody watching" not in scrollback
        assert "Ctrl-D" not in scrollback
        assert "Install-or-update snippet for brscan3" in scrollback
        assert "sudo dpkg --install /tmp/x.deb" in scrollback

    async def test_the_installed_version_prompt_instructs_where_the_record_labels(self) -> None:
        """H265 — the prompt is read with an empty buffer in front of the user, so it says
        what to type and carries the distinction the note makes: the version INSTALLED on
        whichever machine runs it, not the one the install body would produce. The block left
        behind afterwards still labels what was written (#287)."""
        editors, scrollback = await self._editor_screens()
        install_prompt, version_prompt = (call.args[0] for call in editors)

        assert install_prompt == "Enter the commands that install or update brscan3 on nomad:"
        assert version_prompt == "Enter the commands that print the version of the INSTALLED brscan3"
        assert "Installed-version snippet for brscan3" in scrollback

    async def test_the_captured_body_is_printed_full_width_and_whole(self) -> None:
        """G191 — questionary echoes an answer in the column right of the prompt's own text,
        which wrapped a shell line mid-token under a title naming the item. The review prints
        the body itself instead, so a long line survives the scrollback as one line and is
        the record of what was written.
        """
        long_line = "sudo DEBIAN_FRONTEND=noninteractive dpkg --install /var/tmp/pcsw-uat-drift/pcsw-uat-drift_2.0.deb"

        _editors, scrollback = await self._editor_screens(item_id=PACKAGE_BACKED_ID, body=long_line)

        assert long_line in scrollback

    async def test_an_empty_capture_records_nothing(self) -> None:
        """G192 — the body is printed as the record of what the user wrote, and an editor that
        came back empty wrote nothing: the caller re-prompts, and a block asserting otherwise
        would be a record of an answer that was refused.
        """
        console, sink = captured_console(terminal=True)
        group = _unreproducible_group([_entry(PACKAGE_BACKED_ID, label="brscan3")])
        screen = _fake_prompt(ask_side_effect=[{PACKAGE_BACKED_ID: "add_snippet"}, {PACKAGE_BACKED_ID: "skip_once"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=_fake_prompt(ask_return="")),
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        assert "Install-or-update snippet for brscan3" not in sink.getvalue()

    async def test_a_package_backed_kind_opens_one_editor(self) -> None:
        """G182 — dpkg, snap and flatpak answer the version question for their own kind
        (`PKG-FR-MANUAL-VERSION`), so authoring one of those asks for the install body and
        stops there rather than for a command nothing would ever run.
        """
        editors, _scrollback = await self._editor_screens(item_id=PACKAGE_BACKED_ID)

        assert len(editors) == 1
        assert "must change nothing" not in editors[0].kwargs["instruction"]

    async def test_skip_always_choice_yields_skip_always_decision_and_no_snippet(self) -> None:
        """G32."""
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return={"u1": "skip_always"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.decisions["u1"] == Decision.SKIP_ALWAYS
        assert outcome.snippets == {}
        assert "u1" not in outcome.unresolved

    async def test_explicit_skip_once_is_a_resolution_not_unresolved(self) -> None:
        """G33, H115 — `PKG-FR-MANUAL-RESOLUTION`: an explicit "Skip for now" is a real decision, so the item is
        resolved
        for this run and left OUT of `unresolved`."""
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return={"u1": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.decisions["u1"] == Decision.SKIP_ONCE
        assert "u1" not in outcome.unresolved

    async def test_cancelled_select_aborts_the_entire_sync(self) -> None:
        """G38, H149 — Decision 10: a cancelled select (`None`, i.e. Ctrl-C / EOF) means the user wants
        to abort the whole sync, not skip this one item."""
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return=None)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            pytest.raises(SyncAbortedByUser, match="brscan3"),
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        ui.resume.assert_called_once()

    async def test_empty_snippet_body_reprompts_until_a_real_choice(self) -> None:
        """G39 — Decision 10: an empty snippet capture is NOT accepted and does NOT fall through
        to 'unresolved' — the three-way choice is re-prompted until the user gives a real
        snippet or an explicit skip. Here the user submits an empty body, then chooses
        skip-once on the re-prompt."""
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        # First select -> add_snippet (empty body), second select -> skip_once.
        screen = _fake_prompt(ask_side_effect=[{"u1": "add_snippet"}, {"u1": "skip_once"}])
        text_prompt = _fake_prompt(ask_return="")  # empty submission

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        # The empty body was rejected; the re-prompted skip-once is the real resolution.
        assert outcome.snippets == {}
        assert outcome.decisions["u1"] == Decision.SKIP_ONCE
        assert outcome.unresolved == ()

    async def test_empty_snippet_then_real_snippet_is_captured(self) -> None:
        """G41 — Decision 10: after an empty submission the user may re-choose add-snippet and
        supply a real body, which is then captured verbatim."""
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        body = "sudo dpkg --install /tmp/x.deb"
        screen = _fake_prompt(ask_side_effect=[{"u1": "add_snippet"}, {"u1": "add_snippet"}])
        # Empty install body, then the real one.
        text_prompt = _fake_prompt(ask_side_effect=["", body])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.snippets == {"u1": SnippetBodies(install_body=body)}
        assert outcome.unresolved == ()

    async def test_a_whitespace_only_snippet_is_not_a_resolution(self) -> None:
        """G40 — A body of spaces and newlines replays as nothing at all, so accepting it would
        record a "snippet" that resolves the item without installing anything."""
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_side_effect=[{"u1": "add_snippet"}, {"u1": "skip_once"}])
        text_prompt = _fake_prompt(ask_return="   \n\t\n  ")

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.snippets == {}
        assert outcome.decisions["u1"] == Decision.SKIP_ONCE

    async def test_the_snippet_editor_finishes_on_ctrl_d(self) -> None:
        """More discoverable than questionary's default "Alt+Enter or Esc then Enter". This
        binds Ctrl-D as SUBMIT inside the editor only; Ctrl-D as an abort stays unhandled.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return={"u1": "add_snippet"})
        text_prompt = _fake_prompt(ask_return="sudo dpkg --install /tmp/x.deb")

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt) as text,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        assert "Ctrl-D" in text.call_args.kwargs["instruction"]
        assert "Esc" not in text.call_args.kwargs["instruction"]
        bound = {key for binding in text.call_args.kwargs["key_bindings"].bindings for key in binding.keys}
        assert Keys.ControlD in bound

    async def test_the_three_answers_read_as_they_do_on_every_other_screen(self) -> None:
        """H61, H81, H92 — Same keys, same order, same words as an install screen — the act first, then the
        one that lasts a sync, then the one that is recorded.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return={"u1": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        options = decision_list.call_args.kwargs["options"]
        assert [(option.key, option.word) for option in options] == [
            ("y", "install"),
            ("s", "skip now"),
            ("x", "never install"),
        ]
        assert options[0].hint == "write a command snippet that installs it; nomad runs it"
        assert options[1].hint == "do not install on nomad for now; will be asked again next sync"
        assert options[2].hint == "do not install on nomad for good; it is atlas's own, and will not be asked again"
        # #230: the title is the decision the three answers offer. "How should nomad get
        # brscan3?" matched only the first of them. #276: it names what brscan3 is, which the
        # label no longer repeats.
        assert decision_list.call_args.args[0] == "Install manual deb brscan3 on nomad?"

    async def test_ui_resumed_when_snippet_capture_raises(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return={"u1": "add_snippet"})
        text_prompt = _fake_prompt(ask_side_effect=KeyboardInterrupt)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            patch("pcswitcher.jobs.packages.review.questionary.text", return_value=text_prompt),
            pytest.raises(KeyboardInterrupt),
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        ui.pause.assert_called_once()
        ui.resume.assert_called_once()

    async def test_non_interactive_offers_no_capture_and_marks_every_item_unresolved(self) -> None:
        """G46, J38."""
        console = _non_interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3"), _entry("u2", label="cnpg")])

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as screen_mock,
            patch("pcswitcher.jobs.packages.review.questionary.text") as text_mock,
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        screen_mock.assert_not_called()
        text_mock.assert_not_called()
        assert outcome.snippets == {}
        assert set(outcome.unresolved) == {"u1", "u2"}
        assert outcome.was_interactive is False

    async def test_the_row_starts_at_writing_a_snippet(self) -> None:
        """H110 — `PKG-FR-HARMLESS-DEFAULT`: an unreproducible item is an install, and an
        install displaces nothing, so the row opens at the act. The act here is not a
        `Decision` at all — it opens the snippet editor — which is why the default is
        matched against the act option rather than against a decision value.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3")])
        screen = _fake_prompt(ask_return={"u1": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        act = next(option for option in decision_list.call_args.kwargs["options"] if option.is_act)
        assert _screen_defaults(decision_list.call_args) == {"u1": act.value}

    async def test_each_item_gets_a_decision_screen_of_its_own(self) -> None:
        """G42, H40 — ruled by the user: one question per item, because answering "install" opens
        an editor for that item and a later item may need different words — but in the format
        every other screen uses, not a picker of sentences.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _unreproducible_group([_entry("u1", label="brscan3"), _entry("u2", label="cnpg")])
        screen = _fake_prompt(ask_side_effect=[{"u1": "skip_once"}, {"u2": "skip_once"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        assert decision_list.call_count == 2
        assert [len(call.kwargs["rows"]) for call in decision_list.call_args_list] == [1, 1]


RECORDED_BODY = "sudo dpkg --install /var/tmp/pcsw-uat-drift.deb"


def _update_group(item_id: str = PACKAGE_BACKED_ID) -> ReviewGroup:
    """The version-difference screen's group: one item both machines have, with the body the
    registry already holds for it."""
    return ReviewGroup(
        manager="manual_deb",
        action=UNREPRODUCIBLE_UPDATE_REVIEW_ACTION,
        title="Update manual deb versions on nomad?",
        item_noun="manual deb",
        entries=(ReviewEntry(item_id=item_id, label="pcsw-uat-drift (2.0)", action_label="update", detail=None),),
        recorded_bodies={item_id: SnippetBodies(install_body=RECORDED_BODY)},
    )


@pytest.mark.asyncio
class TestTheRecordedSnippetIsOnScreen:
    """#281: the two screens that offer to replay a body already on record show that body
    above their answers. "Is the recorded snippet still right" is what they ask, and an item's
    name is not enough to answer it."""

    @staticmethod
    async def _screen(group: ReviewGroup) -> tuple[Any, str]:
        console, sink = captured_console(terminal=True)
        item_id = group.entries[0].item_id
        screen = _fake_prompt(ask_return={item_id: "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        return decision_list.call_args, sink.getvalue()

    async def test_the_version_difference_screen_prints_the_recorded_install_body(self) -> None:
        """G165 — the answers are "run the recorded snippet" and "rewrite it first", and choosing
        between them means reading it. The block says which machine would run it, because that
        is the machine the answer changes."""
        _call, scrollback = await self._screen(_update_group())

        assert RECORDED_BODY in scrollback
        assert "would run on nomad" in scrollback

    async def test_the_retry_screen_prints_the_body_that_moved_no_version(self) -> None:
        """G173 — same need, one screen over: the replay left the version where it was, so the body
        is what the user is being asked to replace."""
        group = ReviewGroup(
            manager="manual_deb",
            action=UNREPRODUCIBLE_RETRY_REVIEW_ACTION,
            title="Manual deb pcsw-uat-drift on nomad is still 1.0, not 2.0",
            item_noun="manual deb",
            entries=(ReviewEntry(item_id=PACKAGE_BACKED_ID, label="pcsw-uat-drift", action_label="update"),),
            recorded_bodies={PACKAGE_BACKED_ID: SnippetBodies(install_body=RECORDED_BODY)},
        )

        _call, scrollback = await self._screen(group)

        assert RECORDED_BODY in scrollback

    async def test_the_item_is_named_above_the_body_it_is_about(self) -> None:
        """H266 — a panel arriving first left the user reading a snippet with no idea yet why
        it was on screen (#287). The heading names what the screen is about, then the
        evidence, then the question."""
        _call, scrollback = await self._screen(_update_group())

        assert "manual deb pcsw-uat-drift (2.0)" in scrollback
        assert scrollback.index("manual deb pcsw-uat-drift (2.0)") < scrollback.index("would run on nomad")

    async def test_the_resolve_screen_prints_no_block(self) -> None:
        """G193 — an item with nothing recorded has nothing to show: the screen asks the user to
        write the first body, not to judge one."""
        _call, scrollback = await self._screen(_unreproducible_group([_entry(PACKAGE_BACKED_ID, label="brscan3")]))

        assert "would run on nomad" not in scrollback

    async def test_writing_a_new_snippet_is_an_act(self) -> None:
        """G165 — the rewritten body is RUN on nomad, so the answer changes the machine as
        much as replaying the recorded one does. Unmarked it rendered in the skip colour,
        which is also what the retry screen's identical answer already contradicted."""
        call, _scrollback = await self._screen(_update_group())

        assert [(option.key, option.word, option.is_act) for option in call.kwargs["options"]] == [
            ("y", "update", True),
            ("w", "new snippet", True),
            ("s", SKIP_NOW_WORD, False),
        ]

    async def test_a_caller_that_knows_the_outcome_heads_the_block_with_it(self) -> None:
        """G215 — the block over the two screens the converge loop puts says what that body
        DID, because by then it has run; only the screen that offers to run it says it would
        (#294)."""
        group = replace(_update_group(), evidence_title="Recorded snippet — failed on nomad")

        _call, scrollback = await self._screen(group)

        assert "failed on nomad" in scrollback
        assert "would run on nomad" not in scrollback


def _failed_group() -> ReviewGroup:
    """The screen the converge loop puts after the target refused a body."""
    return ReviewGroup(
        manager="manual_deb",
        action=UNREPRODUCIBLE_FAILED_REVIEW_ACTION,
        title="Install manual deb pcsw-uat-drift on nomad?",
        item_noun="manual deb",
        entries=(
            ReviewEntry(
                item_id=PACKAGE_BACKED_ID,
                label="pcsw-uat-drift",
                action_label="install",
                detail="dpkg: error processing archive /tmp/pcsw-uat-drift.deb",
            ),
        ),
        recorded_bodies={PACKAGE_BACKED_ID: SnippetBodies(install_body=RECORDED_BODY)},
        evidence_title="Recorded snippet — failed on nomad",
    )


class TestTheScreenAfterATargetRefusesASnippet:
    """`PKG-FR-MANUAL-FAIL-ITEM`: the body that failed, headed by the fact it failed, over
    the item's own question and its three answers reworded for a body that already exists."""

    async def test_the_body_that_failed_is_shown_under_a_title_saying_so(self) -> None:
        """G212 — "would run on nomad" is false twice over by the time this screen appears:
        that body HAS run, and nomad refused it."""
        _call, scrollback = await TestTheRecordedSnippetIsOnScreen._screen(_failed_group())

        assert RECORDED_BODY in scrollback
        assert "failed on nomad" in scrollback
        assert "would run on nomad" not in scrollback

    async def test_the_three_answers_are_the_items_own_reworded(self) -> None:
        """G212 — a snippet that failed raises no new question, so the answers keep their
        words and their keys; what changes is that the act CORRECTS a body rather than
        writing the first one, and that either skip discards it."""
        call, _scrollback = await TestTheRecordedSnippetIsOnScreen._screen(_failed_group())

        options = call.kwargs["options"]
        assert [(option.key, option.word, option.is_act) for option in options] == [
            ("y", "install", True),
            ("s", SKIP_NOW_WORD, False),
            ("x", "never install", False),
        ]
        assert options[0].hint == "correct the snippet that installs it; nomad runs it"
        assert all("dropped" in option.hint for option in options[1:])
        assert call.args[0] == "Install manual deb pcsw-uat-drift on nomad?"

    async def test_the_machines_own_words_are_on_the_row(self) -> None:
        """G212 — nobody can choose between correcting a body and dropping it without being
        told what broke."""
        call, _scrollback = await TestTheRecordedSnippetIsOnScreen._screen(_failed_group())

        assert call.kwargs["rows"][0].detail == "dpkg: error processing archive /tmp/pcsw-uat-drift.deb"

    async def test_no_flag_answers_it(self) -> None:
        """G212 — the act opens an editor, which no command line can drive
        (`PKG-FR-APPLY-FLAGS-SCOPE`)."""
        assert policy_decision(_failed_group(), ReviewPolicy(apply_installs=True, apply_removals=True)) is None


_QUESTION_MARKER = "<<question>>"


def _marking_prompt(console: Console, answers: Any) -> MagicMock:
    """A prompt that prints a marker line where the real widget would draw itself.

    The review's own prompts render through prompt_toolkit rather than the Rich console, so
    a test asserting what is directly ABOVE a question has nothing to anchor on. This puts
    one line in the scrollback at the moment the question is put.
    """
    prompt = MagicMock()

    def ask() -> object:
        console.print(_QUESTION_MARKER)
        return next(answers)

    prompt.ask = ask
    return prompt


@pytest.mark.asyncio
class TestOneBlankLineBeforeEveryQuestion:
    """#287: every question is separated from whatever precedes it — not only the first one
    after a log panel. Two questions of one job used to run together, the install editor and
    the version editor for one item being the case the issue shows.
    """

    @staticmethod
    async def _scrollback(groups: Sequence[ReviewGroup], answers: Sequence[object]) -> list[str]:
        console, sink = captured_console(terminal=True)
        replies = iter(answers)

        def marking(*_args: object, **_kwargs: object) -> MagicMock:
            return _marking_prompt(console, replies)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", side_effect=marking),
            patch("pcswitcher.jobs.packages.review.questionary.text", side_effect=marking),
        ):
            await review_items(groups, console=console, ui=MagicMock(), **HOSTS)

        return [line.rstrip() for line in sink.getvalue().splitlines()]

    @staticmethod
    def _assert_separated(lines: Sequence[str]) -> None:
        marks = [index for index, line in enumerate(lines) if line == _QUESTION_MARKER]
        assert marks, "the run put no question at all"
        for index in marks:
            assert index and not lines[index - 1], f"no blank line before the question at line {index}: {lines}"
        doubled = any(not first and not second for first, second in pairwise(lines))
        assert not doubled, f"a blank line doubled up: {lines}"

    async def test_two_editors_of_one_item_do_not_run_together(self) -> None:
        """H264 — the install editor and the version editor are two questions of one answer,
        and the second used to open directly under the first's echoed body."""
        group = _unreproducible_group([_entry(UNOWNED_PATH_ID, label="/opt/az")])
        lines = await self._scrollback([group], [{UNOWNED_PATH_ID: "add_snippet"}, "sudo install", "echo 1.0"])

        self._assert_separated(lines)
        assert sum(line == _QUESTION_MARKER for line in lines) == 3

    async def test_a_batch_screen_and_a_report_before_it_are_separated(self) -> None:
        """H264 — the batch screen printed no blank of its own, so it ran into whatever the
        group before it left behind."""
        report = ReviewGroup(
            manager="apt",
            action="report_only",
            title="Version differences (apt packages)",
            entries=(_entry("apt:package:tree", label="tree (2.1.1)", action_label="report"),),
        )
        batch = ReviewGroup(
            manager="apt", action="install", title="Install apt packages on nomad?", entries=(_entry("a"),)
        )
        lines = await self._scrollback([report, batch], [{"a": "apply"}])

        self._assert_separated(lines)

    async def test_a_screen_with_evidence_is_separated_from_its_own_question(self) -> None:
        """H264 — the heading owns the blank in front of the screen and the question owns the
        one in front of itself, so neither the panels nor the two ever double up."""
        lines = await self._scrollback(
            [_apt_config_group([_apt_config_entry()])], [{"apt:config:99-pcsw-uat": "apply"}]
        )

        self._assert_separated(lines)


def _ownership_group(*, label: str = "qemu-guest-agent (1:8.2.2+ds-0ubuntu1.18)") -> ReviewGroup:
    return ReviewGroup(
        manager="manual_deb",
        action=SNIPPET_OWNERSHIP_REVIEW_ACTION,
        title="atlas has install snippets for packages apt can install too",
        item_noun="manual deb",
        entries=(
            ReviewEntry(
                item_id=PACKAGE_BACKED_ID,
                label=label,
                action_label="drop the snippet",
                detail="apt would install it from http://ftp.belnet.be/ubuntu",
            ),
        ),
        recorded_bodies={PACKAGE_BACKED_ID: SnippetBodies(install_body=RECORDED_BODY)},
    )


@pytest.mark.asyncio
class TestWhoInstalledItScreen:
    """`PKG-FR-DEB-AMBIGUITY`: a snippet on record for a package apt can install too is a
    state nothing on either machine resolves, so the screen asks who put it there — two
    answers, neither of them recorded anywhere.
    """

    @staticmethod
    async def _screen(answer: str, *, group: ReviewGroup | None = None) -> tuple[Any, str, ReviewOutcome]:
        console, sink = captured_console(terminal=True)
        screen = _fake_prompt(ask_return={PACKAGE_BACKED_ID: answer})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items(
                [group if group is not None else _ownership_group()], console=console, ui=MagicMock(), **HOSTS
            )

        return decision_list.call_args, sink.getvalue(), outcome

    async def test_two_answers_and_the_row_starts_on_keeping_the_snippet(self) -> None:
        """G196 — the act deletes the user's own work, so it is chosen rather than defaulted,
        and there is no permanent answer: nothing here may be recorded, which is what makes
        the question come back while the state does.
        """
        call, _scrollback, _outcome = await self._screen("skip_once")

        assert [(option.key, option.word, option.is_permanent) for option in call.kwargs["options"]] == [
            ("y", "apt did", False),
            ("k", "I did", False),
        ]
        assert _screen_defaults(call) == {PACKAGE_BACKED_ID: Decision.SKIP_ONCE}

    async def test_the_recorded_snippet_and_apts_own_answer_are_both_on_screen(self) -> None:
        """G197 — the question is which of the two put the package there, so both claims are
        printed: the body on record, and the repository apt says it would install from."""
        call, scrollback, _outcome = await self._screen("skip_once")

        assert RECORDED_BODY in scrollback
        assert call.kwargs["rows"][0].detail == "apt would install it from http://ftp.belnet.be/ubuntu"
        assert "atlas" in call.args[0]
        # H266 — the heading names the subject before the body, never the other way round.
        assert scrollback.index("manual deb qemu-guest-agent") < scrollback.index(RECORDED_BODY)

    async def test_saying_apt_did_it_records_the_act(self) -> None:
        """G198 — the answer that gives the package back to apt is `APPLY`, which the job then
        turns into the deletion of the entry."""
        _call, _scrollback, outcome = await self._screen("apply")

        assert outcome.decisions == {PACKAGE_BACKED_ID: Decision.APPLY}

    async def test_keeping_the_snippet_prints_how_to_stop_being_asked(self) -> None:
        """G199 — keeping it leaves both machines exactly as they were, which is the state the
        question is raised on; without the pin the user answers and is asked again next sync.
        """
        _call, scrollback, outcome = await self._screen("skip_once")

        assert outcome.decisions == {PACKAGE_BACKED_ID: Decision.SKIP_ONCE}
        assert "/etc/apt/preferences.d/keep-qemu-guest-agent" in scrollback
        assert "Pin-Priority: -1" in scrollback
        # The weaker lever is named as weaker, never as an equivalent.
        assert "'apt-mark hold' is the weaker lever" in scrollback

    async def test_giving_the_package_back_to_apt_prints_no_pin_guidance(self) -> None:
        """G200 — the entry is about to be deleted, so there is nothing left to be asked about
        and a pin file in front of the user would be advice against their own answer."""
        _call, scrollback, _outcome = await self._screen("apply")

        assert "preferences.d" not in scrollback

    async def test_each_package_is_answered_right_after_its_snippet_is_shown(self) -> None:
        """G201 — one screen per package, for the reason every screen that prints a body is:
        a batch would print three or four and then ask about all of them at once."""
        second = ReviewEntry(item_id=UNOWNED_PATH_ID, label="other (2.0)", action_label="drop the snippet")
        group = ReviewGroup(
            manager="manual_deb",
            action=SNIPPET_OWNERSHIP_REVIEW_ACTION,
            title="atlas has install snippets for packages apt can install too",
            item_noun="manual deb",
            entries=(*_ownership_group().entries, second),
            recorded_bodies={PACKAGE_BACKED_ID: SnippetBodies(install_body=RECORDED_BODY)},
        )
        console = _interactive_console()
        screen = _fake_prompt(ask_side_effect=[{PACKAGE_BACKED_ID: "apply"}, {UNOWNED_PATH_ID: "skip_once"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        assert [len(call.kwargs["rows"]) for call in decision_list.call_args_list] == [1, 1]
        assert outcome.decisions == {PACKAGE_BACKED_ID: Decision.APPLY, UNOWNED_PATH_ID: Decision.SKIP_ONCE}


@pytest.mark.asyncio
class TestCollateralGroupResolution:
    """`PKG-FR-COLLATERAL-MANUAL`: a `COLLATERAL_REVIEW_ACTION` group gets the three-way per-entry flow
    (apply / keep the package / stop the sync), recorded against `entry.item_id` (which the caller,
    `AptSyncJob`, maps onto the triggering install), never a checkbox tick.
    """

    async def test_apply_records_apply(self) -> None:
        """H28 — letting the collateral happen records the act against the entry."""
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group([_entry("apt:package:pkg-a", label="other-manual")])
        screen = _fake_prompt(ask_return={"apt:package:pkg-a": "apply"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.decisions["apt:package:pkg-a"] == Decision.APPLY

    async def test_skip_records_skip_once(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group([_entry("apt:package:pkg-a", label="other-manual")])
        screen = _fake_prompt(ask_return={"apt:package:pkg-a": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.decisions["apt:package:pkg-a"] == Decision.SKIP_ONCE

    async def test_abort_raises_sync_aborted_by_user_naming_the_collateral_package(self) -> None:
        """D26, H153 — the explicit "stop the sync" answer ends the run, naming the package."""
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group([_entry("apt:package:pkg-a", label="other-manual")])
        screen = _fake_prompt(ask_return={"apt:package:pkg-a": "stop_sync"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            pytest.raises(SyncAbortedByUser, match="other-manual"),
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        ui.pause.assert_called_once()
        ui.resume.assert_called_once()

    async def test_ctrl_c_at_a_collateral_screen_aborts_the_whole_sync(self) -> None:
        """H151 — Ctrl-C is not the same gesture as the "stop the sync" answer, and it
        reaches a different line of code: `_ask_about_one_item` sees `None` from the prompt
        and raises before this group's own handling ever runs. It must still end the sync
        rather than fall through as a decline, and it names the package the screen was
        about.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group(
            [_entry("apt:package:pkg-a", label="other-manual"), _entry("apt:package:pkg-b", label="second-manual")]
        )
        screen = _fake_prompt(ask_return=None)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
            pytest.raises(SyncAbortedByUser, match="other-manual"),
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        # The second package is never put on a screen: the abort stops the whole review.
        assert decision_list.call_count == 1
        ui.resume.assert_called_once()

    async def test_the_row_starts_at_keeping_the_package(self) -> None:
        """H109 — `PKG-FR-HARMLESS-DEFAULT`: confirming this screen unread must protect the
        package, so the row opens on the skip and not on the act that loses it.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group([_entry("apt:package:pkg-a", label="other-manual")])
        screen = _fake_prompt(ask_return={"apt:package:pkg-a": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        assert _screen_defaults(decision_list.call_args) == {"apt:package:pkg-a": Decision.SKIP_ONCE}
        act = next(option for option in decision_list.call_args.kwargs["options"] if option.is_act)
        assert decision_list.call_args.kwargs["rows"][0].default != act.value

    async def test_bracketed_collateral_label_renders_without_markup_error(self) -> None:
        """D27 — T-02-02: a collateral package name containing bracket characters must not reach
        a Rich `Panel`/console as a bare `str`, or markup parsing raises `MarkupError`.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group([_entry("apt:package:pkg-a", label="pkg[weird]name")])
        screen = _fake_prompt(ask_return={"apt:package:pkg-a": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        assert outcome.decisions["apt:package:pkg-a"] == Decision.SKIP_ONCE

    async def test_each_package_gets_a_decision_screen_of_its_own(self) -> None:
        """D18, H39 — One question per package — the causes and effects differ per item, so one legend
        could not phrase them — in the format every other screen uses.
        """
        console = _interactive_console()
        ui = MagicMock()
        group = _collateral_group(
            [_entry("apt:package:pkg-a", label="other-manual"), _entry("apt:package:pkg-b", label="second-manual")]
        )
        screen = _fake_prompt(ask_side_effect=[{"apt:package:pkg-a": "skip_once"}, {"apt:package:pkg-b": "skip_once"}])

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        assert decision_list.call_count == 2
        assert [len(call.kwargs["rows"]) for call in decision_list.call_args_list] == [1, 1]

    async def test_non_interactive_collateral_entries_skip_once_and_are_not_unresolved(self) -> None:
        """D28, J40 — `PKG-FR-NO-TERMINAL`: without a TTY a collateral entry comes back SKIP_ONCE like every other
        item (the install it gates is simply not approved) and is never flagged unresolved
        — that status is reserved for unreproducible items.
        """
        console = _non_interactive_console()
        ui = MagicMock()
        group = _collateral_group([_entry("apt:package:pkg-a", label="other-manual")])

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as screen_mock,
        ):
            outcome = await review_items([group], console=console, ui=ui, **HOSTS)

        screen_mock.assert_not_called()
        assert outcome.decisions["apt:package:pkg-a"] == Decision.SKIP_ONCE
        assert outcome.unresolved == ()


def _conflict_group(entries: Sequence[ReviewEntry]) -> ReviewGroup:
    return ReviewGroup(
        manager="apt",
        action=REPO_CONFLICT_REVIEW_ACTION,
        title="Resolve apt repository conflicts",
        entries=tuple(entries),
        item_noun="apt repository file",
    )


def _conflict_entry(
    *, target_version: str = "deb https://old.example.com stable main\n", source_version: str = "Types: deb\n"
) -> ReviewEntry:
    return ReviewEntry(
        item_id="apt:conflict:vendor.list",
        label="vendor.list",
        action_label="overwrite",
        detail=(
            "vendor.list is different on the two machines, and nomad installs curl from it — package you "
            "marked as specific to nomad, so a sync normally leaves it alone"
        ),
        versions=(target_version, source_version),
    )


@pytest.mark.asyncio
class TestRepoConflictGroupResolution:
    """Ruling 6: a `REPO_CONFLICT_REVIEW_ACTION` group is the ordinary decision screen with
    only two answers — overwrite or skip once — preceded by both whole file versions, and
    never a third answer.
    """

    async def test_overwrite_records_apply(self) -> None:
        console = _interactive_console()
        ui = MagicMock()
        screen = _fake_prompt(ask_return={"apt:conflict:vendor.list": "apply"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([_conflict_group([_conflict_entry()])], console=console, ui=ui, **HOSTS)

        assert outcome.decisions == {"apt:conflict:vendor.list": Decision.APPLY}

    async def test_only_two_answers_are_offered_and_the_row_starts_skipped(self) -> None:
        """C31, H108, H116, H138 — An overwrite displaces software the target explicitly marked machine-specific,
        so it is chosen, never defaulted — and it records nothing either way.
        """
        console = _interactive_console()
        ui = MagicMock()
        screen = _fake_prompt(ask_return={"apt:conflict:vendor.list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items([_conflict_group([_conflict_entry()])], console=console, ui=ui, **HOSTS)

        assert outcome.decisions == {"apt:conflict:vendor.list": Decision.SKIP_ONCE}
        # `<s>` means "skip now" on every screen of the review; which version survives is
        # said in the answer's hint, not by giving this one screen its own second word.
        assert _screen_words(decision_list.call_args) == ["overwrite", "skip now"]
        assert _screen_defaults(decision_list.call_args) == {"apt:conflict:vendor.list": Decision.SKIP_ONCE}

    async def test_each_conflicting_file_is_answered_right_after_it_is_shown(self) -> None:
        """C32, H38 — Ruled by the user, replacing the batch: two whole file bodies per entry meant a
        batched screen asked about definitions that had already scrolled off.
        """
        console = _interactive_console()
        ui = MagicMock()
        first = _conflict_entry()
        second = ReviewEntry(
            item_id="apt:conflict:other.list",
            label="other.list",
            action_label="overwrite",
            versions=("a\n", "b\n"),
        )
        screen = _fake_prompt(
            ask_side_effect=[{"apt:conflict:vendor.list": "apply"}, {"apt:conflict:other.list": "skip_once"}]
        )

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items([_conflict_group([first, second])], console=console, ui=ui, **HOSTS)

        assert decision_list.call_count == 2
        assert [len(call.kwargs["rows"]) for call in decision_list.call_args_list] == [1, 1]
        assert outcome.decisions == {
            "apt:conflict:vendor.list": Decision.APPLY,
            "apt:conflict:other.list": Decision.SKIP_ONCE,
        }

    async def test_both_whole_versions_are_shown_and_no_unified_diff(self) -> None:
        """C29, H94 — The user's own words: a diff of two repository definitions is not readable. The
        source's file comes first — it is the one the screen proposes — then the target's,
        each whole.
        """
        console, _out = captured_console(terminal=True)
        ui = MagicMock()
        entry = _conflict_entry(
            target_version="deb https://old.example.com stable main\n",
            source_version="deb https://new.example.com noble main\n",
        )
        screen = _fake_prompt(ask_return={"apt:conflict:vendor.list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_conflict_group([entry])], console=console, ui=ui, **HOSTS)

        printed = _screens(decision_list)
        assert "old.example.com" in printed
        assert "new.example.com" in printed
        assert printed.index("new.example.com") < printed.index("old.example.com")
        assert "@@" not in printed and "\n-deb" not in printed

    async def test_each_version_panel_is_titled_with_the_machine_that_holds_it(self) -> None:
        """C30, H65 — The user's ruling: no screen says "the target". The two panels are titled with the
        two machines' own names, and the target's says what this screen's own act would do
        to the copy it holds — overwrite it, which is the word beside the key.
        """
        console, _out = captured_console(terminal=True)
        ui = MagicMock()
        screen = _fake_prompt(ask_return={"apt:conflict:vendor.list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_conflict_group([_conflict_entry()])], console=console, ui=ui, **HOSTS)

        printed = _screens(decision_list)
        assert "On atlas" in printed
        assert "On nomad now, would be overwritten by atlas version above" in printed
        assert "the target" not in printed
        assert "the source" not in printed

    async def test_the_question_names_what_the_file_is_and_which(self) -> None:
        """C186 — one row is on screen, so a title naming the group reads as an offer to
        answer for all of them at once (#277)."""
        console, _out = captured_console(terminal=True)
        ui = MagicMock()
        screen = _fake_prompt(ask_return={"apt:conflict:vendor.list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_conflict_group([_conflict_entry()])], console=console, ui=ui, **HOSTS)

        assert decision_list.call_args.args[0] == "Overwrite apt repository file vendor.list on nomad?"

    async def test_a_version_panel_ends_on_its_last_line_of_content(self) -> None:
        """A file body's own trailing newline renders as an empty last line inside the
        panel border — every other panel in the review had the same trailing gap.
        """
        console, _out = captured_console(terminal=True, width=60)
        ui = MagicMock()
        entry = _conflict_entry(target_version="deb https://old.example.com stable main\n", source_version="x\n")
        screen = _fake_prompt(ask_return={"apt:conflict:vendor.list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_conflict_group([entry])], console=console, ui=ui, **HOSTS)

        lines = [line.rstrip() for line in _screens(decision_list).splitlines()]
        content = next(index for index, line in enumerate(lines) if "old.example.com" in line)
        assert lines[content + 1].startswith("╰"), lines[content : content + 3]

    async def test_a_bracketed_filename_in_a_conflict_panel_renders_without_markup_error(self) -> None:
        """C40 — T-02-02: neither the filename nor either file body may reach Rich as a bare
        `str`. This screen is the only one that prints whole FILES, and a repository
        definition is exactly where a bracketed path shows up — one that Rich reads as a
        closing tag raises `MarkupError` and takes the review down with it.
        """
        console = _interactive_console()
        ui = MagicMock()
        entry = ReviewEntry(
            item_id="apt:conflict:vendor[1].list",
            label="vendor[1].list",
            action_label="overwrite",
            detail="feeds [curl]",
            versions=(
                "# migrated from [/etc/apt/sources.list]\n"
                "deb [signed-by=/etc/apt/keyrings/v.gpg] https://a.example.com s m\n",
                "Types: deb\nURIs: https://a.example.com\nSigned-By: [/etc/apt/keyrings/v.gpg]\n",
            ),
        )
        screen = _fake_prompt(ask_return={"apt:conflict:vendor[1].list": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            outcome = await review_items([_conflict_group([entry])], console=console, ui=ui, **HOSTS)

        assert outcome.decisions == {"apt:conflict:vendor[1].list": Decision.SKIP_ONCE}

    async def test_ctrl_c_aborts_the_sync_naming_the_screen(self) -> None:
        """C41, H150 — Ctrl-C at a repository-conflict screen ends the sync, naming the file."""
        console = _interactive_console()
        ui = MagicMock()
        screen = _fake_prompt(ask_return=None)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            pytest.raises(SyncAbortedByUser, match=r"vendor\.list"),
        ):
            await review_items([_conflict_group([_conflict_entry()])], console=console, ui=ui, **HOSTS)

        ui.resume.assert_called_once()

    async def test_non_interactive_conflict_entries_skip_once_and_are_not_unresolved(self) -> None:
        """C42, J41."""
        console = _non_interactive_console()
        ui = MagicMock()

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items([_conflict_group([_conflict_entry()])], console=console, ui=ui, **HOSTS)

        decision_list.assert_not_called()
        assert outcome.decisions == {"apt:conflict:vendor.list": Decision.SKIP_ONCE}
        assert outcome.unresolved == ()


_CONF_TARGET_BODY = 'APT::Install-Recommends "true";\n'
_CONF_SOURCE_BODY = 'APT::Install-Recommends "false";\n'


def _apt_config_group(entries: Sequence[ReviewEntry]) -> ReviewGroup:
    """The ordinary CHANGE group for `/etc/apt/apt.conf.d`, as `sync_core` builds it: three
    answers, and `overwrites_authored_content` because replacing a file the target's own
    user wrote is as irreversible as a deletion."""
    return ReviewGroup(
        manager="apt",
        action="change",
        title="Update apt configuration files on nomad?",
        entries=tuple(entries),
        overwrites_authored_content=True,
        item_noun="apt configuration file",
    )


def _apt_config_entry(
    *,
    item_id: str = "apt:config:99-pcsw-uat",
    label: str = "99-pcsw-uat",
    target_version: str = _CONF_TARGET_BODY,
    source_version: str = _CONF_SOURCE_BODY,
) -> ReviewEntry:
    return ReviewEntry(item_id=item_id, label=label, action_label="update", versions=(target_version, source_version))


@pytest.mark.asyncio
class TestAptConfigOverwriteScreen:
    """#277: an `apt.conf.d` file both machines hold is answered off a diff of the two file
    bodies, on the same one-file-at-a-time screen the repository conflict uses — but with its
    own three answers, since this one CAN be recorded (`PKG-FR-APTCONF`).
    """

    async def test_each_file_is_answered_on_its_own_screen(self) -> None:
        """C182 — one screen per file, not a batch: two whole bodies per entry scroll the
        earlier ones away, which is the same reason the conflict screen is per file."""
        console, _out = captured_console(terminal=True)
        ui = MagicMock()
        second = _apt_config_entry(item_id="apt:config:98-other", label="98-other", target_version="Y\n")
        screen = _fake_prompt(
            ask_side_effect=[
                {"apt:config:99-pcsw-uat": "skip_always"},
                {"apt:config:99-pcsw-uat": "target"},
                {"apt:config:98-other": "apply"},
            ]
        )

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items(
                [_apt_config_group([_apt_config_entry(), second])], console=console, ui=ui, **HOSTS
            )

        first = decision_list.call_args_list[0].kwargs["body"]
        assert [len(call.kwargs["rows"]) for call in decision_list.call_args_list[:2]] == [1, 1]
        assert '"false"' in first
        assert '"true"' in first
        assert "On atlas" in first
        assert "On nomad now" in first
        assert outcome.decisions["apt:config:98-other"] == Decision.APPLY

    async def test_the_question_names_what_the_file_is_and_which(self) -> None:
        """C186 — `Update apt configuration files on nomad?` over a single row read as an
        offer to answer for all of them at once (#277)."""
        console, out = captured_console(terminal=True)
        ui = MagicMock()
        screen = _fake_prompt(ask_return={"apt:config:99-pcsw-uat": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_apt_config_group([_apt_config_entry()])], console=console, ui=ui, **HOSTS)

        assert decision_list.call_args.args[0] == "Update apt configuration file 99-pcsw-uat on nomad?"
        assert not out.getvalue().strip(), "the question names the file, so no heading repeats it"

    async def test_the_permanent_answer_survives_the_move_to_the_file_screen(self) -> None:
        """C182 — this file is still the one apt item a user can settle for good, and its row
        still starts at skip-once (`PKG-FR-HARMLESS-DEFAULT`): the bodies are evidence, not a
        change of what the screen offers."""
        console = _interactive_console()
        ui = MagicMock()
        screen = _fake_prompt(ask_return={"apt:config:99-pcsw-uat": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items([_apt_config_group([_apt_config_entry()])], console=console, ui=ui, **HOSTS)

        assert _screen_words(decision_list.call_args) == ["update", "skip now", "never update"]
        assert _screen_defaults(decision_list.call_args) == {"apt:config:99-pcsw-uat": Decision.SKIP_ONCE}
        assert outcome.decisions == {"apt:config:99-pcsw-uat": Decision.SKIP_ONCE}

    async def test_an_empty_file_says_so_rather_than_printing_an_empty_panel(self) -> None:
        """C183 — an empty box reads as "this file is empty", which is a claim about the
        machine. A read that failed never gets here (the probe fails the job on it), so the
        words are true whenever they appear."""
        console, _out = captured_console(terminal=True)
        screen = _fake_prompt(ask_return={"apt:config:99-pcsw-uat": "skip_once"})
        entry = ReviewEntry(item_id="apt:config:99-pcsw-uat", label="99-pcsw-uat", action_label="add", content="\n \n")

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_config_group("install", [entry])], console=console, ui=MagicMock(), **HOSTS)

        assert "this file has no content" in _screens(decision_list)

    async def test_a_file_too_long_to_print_is_cut_and_says_how_much_is_missing(self) -> None:
        """C184 — the body is whatever the machine turned out to hold. A file long enough to
        scroll its own question off the terminal is as unanswerable as the digest this
        printing replaced, so it is cut and the cut is stated."""
        console, out = captured_console(terminal=True)
        body = "".join(f'APT::Line-{index} "x";\n' for index in range(200))
        screen = _fake_prompt(ask_return={"apt:config:99-pcsw-uat": "skip_once"})
        entry = ReviewEntry(item_id="apt:config:99-pcsw-uat", label="99-pcsw-uat", action_label="add", content=body)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
        ):
            await review_items([_config_group("install", [entry])], console=console, ui=MagicMock(), **HOSTS)

        printed = out.getvalue()
        assert "APT::Line-59" in printed
        assert "APT::Line-60" not in printed
        assert "140 more lines not shown" in printed

    async def test_a_diff_taller_than_the_terminal_is_printed_above_its_question(self) -> None:
        """C194 — a prompt clips what does not fit the terminal without saying so, and the
        user would answer about lines that were never on screen."""
        console, out = captured_console(terminal=True)
        body = "".join(f'APT::Line-{index} "x";\n' for index in range(200))
        screen = _fake_prompt(ask_return={"apt:config:99-pcsw-uat": "skip_once"})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items(
                [_apt_config_group([_apt_config_entry(target_version=body)])],
                console=console,
                ui=MagicMock(),
                **HOSTS,
            )

        printed = out.getvalue()
        assert printed.index("apt configuration file 99-pcsw-uat") < printed.index("APT::Line-0 ")
        assert "APT::Line-199" in printed
        assert decision_list.call_args.kwargs["body"] is None

    async def test_the_follow_up_comes_straight_after_that_file_and_reprints_nothing(self) -> None:
        """C185 — "whose own version is it?" is unanswerable from a filename, so it is asked
        while the diff is still directly above it (`PKG-FR-MARK-SIDE`). Nothing is
        printed twice: a reprint existed only because the batch screen came after every
        other file's."""
        console, _out = captured_console(terminal=True)
        ui = MagicMock()
        second = _apt_config_entry(item_id="apt:config:98-other", label="98-other", target_version="Y\n")
        screen = _fake_prompt(
            ask_side_effect=[
                {"apt:config:99-pcsw-uat": "skip_always"},
                {"apt:config:99-pcsw-uat": "both"},
                {"apt:config:98-other": "apply"},
            ]
        )

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            outcome = await review_items(
                [_apt_config_group([_apt_config_entry(), second])], console=console, ui=ui, **HOSTS
            )

        titles = [call.args[0] for call in decision_list.call_args_list]
        assert titles == [
            "Update apt configuration file 99-pcsw-uat on nomad?",
            "Kept for good — whose own version is it?",
            "Update apt configuration file 98-other on nomad?",
        ]
        assert len(decision_list.call_args_list[1].kwargs["rows"]) == 1
        bodies = [call.kwargs.get("body") for call in decision_list.call_args_list]
        assert bodies[0] is not None
        assert bodies[1] is None, "the follow-up reprints nothing"
        assert bodies[2] is not None
        assert outcome.mark_sides == {"apt:config:99-pcsw-uat": MarkSide.BOTH}


@pytest.mark.asyncio
class TestTheMachineSpecificFollowUp:
    """#278 — the screen's keys index the machines it shows, and nothing on it is
    pre-answered (`PKG-FR-MARK-SIDE`, `PKG-FR-HARMLESS-DEFAULT`)."""

    @staticmethod
    async def _follow_up_call() -> Any:
        """Build the follow-up by answering the conflicting file permanently, and return the
        `decision_list` call that built it."""
        console = _interactive_console()
        screen = _fake_prompt(
            ask_side_effect=[{"apt:config:99-pcsw-uat": "skip_always"}, {"apt:config:99-pcsw-uat": "both"}]
        )
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([_apt_config_group([_apt_config_entry()])], console=console, ui=MagicMock(), **HOSTS)
        return decision_list.call_args_list[1]

    async def test_the_keys_number_the_machines_in_the_order_the_screen_lists_them(self) -> None:
        """H260 — the digits index the two machines as the block lists them, which reads the
        same for any pair of hostnames. An initial can collide between machines; a role
        letter is the code's frame and depends on the end the run was launched from."""
        call = await self._follow_up_call()

        assert _screen_keys(call) == ["1", "2", "b"]
        assert _screen_words(call) == ["atlas", "nomad", "both"]

    async def test_no_key_here_means_something_else_on_another_screen(self) -> None:
        """H260 — the follow-up now renders one keystroke below the item's own question, so a
        key that answers `skip now` there must not answer a machine here. Digits answer
        nothing anywhere else, and `b` is spent on no other screen."""
        call = await self._follow_up_call()

        assert SKIP_NOW_WORD not in _screen_words(call)
        assert all(option.is_permanent for option in call.kwargs["options"])
        # `y`, `s` and `x` are the act, skip-now and permanent keys of every item screen.
        assert not {"y", "s", "x"} & set(_screen_keys(call))

    async def test_no_row_starts_answered(self) -> None:
        """H258 — neither machine is the holder by right (that is why the screen exists) and
        the record it writes is permanent, so a confirmed-unread screen must not be
        indistinguishable from a decision."""
        call = await self._follow_up_call()

        assert _screen_defaults(call) == {"apt:config:99-pcsw-uat": UNANSWERED}

    async def test_a_run_with_no_terminal_asks_nothing_and_records_no_mark(self) -> None:
        """H256 — `PKG-FR-MARK-SIDE`: never asked where no human answered. The
        non-interactive return comes before the screen, which is also what keeps a screen
        that now refuses a bare `<enter>` off a path with nobody to press a key."""
        console = _non_interactive_console()

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items(
                [_apt_config_group([_apt_config_entry()])], console=console, ui=MagicMock(), **HOSTS
            )

        decision_list.assert_not_called()
        assert outcome.mark_sides == {}
        assert outcome.decisions == {"apt:config:99-pcsw-uat": Decision.SKIP_ONCE}

    async def test_an_automation_answered_run_records_no_mark_even_on_a_permanent_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """H256 — the one path that CAN produce the permanent answer without a human. It
        returns before the screen, so the mark it would raise is never given a side."""
        monkeypatch.setenv(PACKAGE_REVIEW_AUTOMATION_ENV, json.dumps({"apt:config:99-pcsw-uat": "skip_always"}))
        console = _interactive_console()

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items(
                [_apt_config_group([_apt_config_entry()])], console=console, ui=MagicMock(), **HOSTS
            )

        decision_list.assert_not_called()
        assert outcome.decisions == {"apt:config:99-pcsw-uat": Decision.SKIP_ALWAYS}
        assert outcome.mark_sides == {}


@pytest.mark.asyncio
class TestAnswerSentencesNameTheMachineAsASet:
    """`PKG-FR-ANSWERS-AS-A-SET`: the answers on one screen are read together, so the
    machine is named in every sentence or in none of them. A set where one answer says
    "nomad" and its neighbour says nothing reads as though only the first one happens
    there.

    Asserted over every screen kind at once rather than incidentally per screen, because
    the rule is about the SET and no single-screen assertion can state it.
    """

    _GROUPS: ClassVar[dict[str, ReviewGroup]] = {
        "install": ReviewGroup(
            manager="apt", action="install", title="Install apt packages on nomad?", entries=(_entry("a"),)
        ),
        "change": ReviewGroup(
            manager="snap",
            action="change",
            title="Align snap versions on nomad?",
            entries=(_entry("a", action_label="change"),),
        ),
        "remove": ReviewGroup(
            manager="apt",
            action="remove",
            title="Remove apt packages",
            entries=(_entry("a", action_label="remove"),),
        ),
        "repo_conflict": ReviewGroup(
            manager="apt",
            action=REPO_CONFLICT_REVIEW_ACTION,
            title="Resolve apt repository conflicts",
            entries=(_entry("a", label="vendor.list", action_label="overwrite"),),
        ),
        "repo_removal": ReviewGroup(
            manager="apt",
            action=REPO_REMOVAL_REVIEW_ACTION,
            title="Delete apt pin files atlas no longer has",
            entries=(_entry("a", label="99-vendor.pref", action_label="delete"),),
        ),
        "collateral": ReviewGroup(
            manager="apt",
            action=COLLATERAL_REVIEW_ACTION,
            title="Resolve apt manual-collateral removals",
            entries=(_entry("a", label="fortunes", action_label="install sl anyway"),),
        ),
        "unreproducible": ReviewGroup(
            manager="apt",
            action=UNREPRODUCIBLE_REVIEW_ACTION,
            title="Resolve apt items with no reproducible install",
            entries=(_entry("a", label="brscan3"),),
        ),
    }

    @staticmethod
    async def _hints(group: ReviewGroup) -> list[str]:
        console = _interactive_console()
        screen = _fake_prompt(ask_return={entry.item_id: "skip_once" for entry in group.entries})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        return [option.hint for option in decision_list.call_args.kwargs["options"]]

    @pytest.mark.parametrize("kind", list(_GROUPS))
    async def test_every_answer_on_one_screen_names_a_machine_or_none_of_them_does(self, kind: str) -> None:
        """H93, H96 — the two hostnames are the only machine words a hint may use, so a
        hint that names neither is the odd one out whichever way the screen went.
        """
        hints = await self._hints(self._GROUPS[kind])

        naming = [hint for hint in hints if "nomad" in hint or "atlas" in hint]
        assert naming in ([], hints), hints

    async def test_the_repository_conflict_screen_says_which_version_survives_a_skip(self) -> None:
        """H93 — two answers, so the skip cannot be read as "nothing happens": it says whose
        version stays and that the question returns next sync.
        """
        act_hint, skip_hint = await self._hints(self._GROUPS["repo_conflict"])

        assert "nomad" in act_hint
        assert "keep nomad's version" in skip_hint
        assert "will be asked again next sync" in skip_hint


# ---------------------------------------------------------------------------------
# Decision 10: `unresolved` is unrepresentable in an interactive flow, so
# `UnreproducibleSyncJob` no longer overrides `_unresolved_as_failures` — an interactive
# review always resolves every item (or aborts the whole sync). These apply()-only tests
# pin that a `ReviewOutcome` carrying `unresolved` (only ever produced non-interactively
# now) never fails the job on that basis. A thin subclass fixes name/manager_id.
# ---------------------------------------------------------------------------------


class _FakeUnreproducibleJob(ManualDebSyncJob):
    name: ClassVar[str] = "fake_unrepro"
    manager_id: ClassVar[str] = "fake"


def _unresolved_job_context(*, dry_run: bool = False) -> JobContext:
    source = MagicMock()
    source.run_command = AsyncMock(return_value=CommandResult(0, "", ""))
    target = MagicMock()
    target.run_command = AsyncMock(return_value=CommandResult(0, "", ""))
    return JobContext(
        config={},
        source=source,
        target=target,
        event_bus=MagicMock(),
        session_id="test-1234",
        source_hostname="source-host",
        target_hostname="target-host",
        dry_run=dry_run,
    )


def _unreproducible_diff(item_id: str) -> ItemDiff:
    return ItemDiff(
        item_class=ItemClass.UNREPRODUCIBLE,
        diff_class=DiffClass.UNREPRODUCIBLE,
        action=DiffAction.REPORT_ONLY,
        item_id=item_id,
        label=item_id,
        detail=None,
    )


@pytest.mark.asyncio
class TestUnresolvedNeverFailsTheJob:
    async def test_interactive_unresolved_does_not_raise(self) -> None:
        """Decision 10: an interactive review can no longer produce `unresolved`, so the
        job no longer fails on it — even a hand-built interactive outcome carrying an
        unresolved id applies cleanly (the override that used to fail it is gone)."""
        context = _unresolved_job_context()
        job = _FakeUnreproducibleJob(context)
        diff = _unreproducible_diff("unreproducible:apt-no-candidate:brscan3")
        plan = PackagePlan(manager="fake", diffs=(diff,), groups=())
        job.accept_review(plan, ReviewOutcome(decisions={}, was_interactive=True, unresolved=(diff.item_id,)))

        await job.apply()  # must not raise

    async def test_interactive_resolved_does_not_raise(self) -> None:
        context = _unresolved_job_context()
        job = _FakeUnreproducibleJob(context)
        diff = _unreproducible_diff("unreproducible:apt-no-candidate:brscan3")
        plan = PackagePlan(manager="fake", diffs=(diff,), groups=())
        job.accept_review(plan, ReviewOutcome(decisions={}, was_interactive=True, unresolved=()))

        await job.apply()  # must not raise

    async def test_non_interactive_unresolved_does_not_raise_on_that_basis_alone(self) -> None:
        """J39."""
        context = _unresolved_job_context()
        job = _FakeUnreproducibleJob(context)
        diff = _unreproducible_diff("unreproducible:apt-no-candidate:brscan3")
        plan = PackagePlan(manager="fake", diffs=(diff,), groups=())
        job.accept_review(plan, ReviewOutcome(decisions={}, was_interactive=False, unresolved=(diff.item_id,)))

        await job.apply()  # must not raise

    async def test_dry_run_unresolved_does_not_raise_on_that_basis_alone(self) -> None:
        """J62."""
        context = _unresolved_job_context(dry_run=True)
        job = _FakeUnreproducibleJob(context)
        diff = _unreproducible_diff("unreproducible:apt-no-candidate:brscan3")
        plan = PackagePlan(manager="fake", diffs=(diff,), groups=())
        job.accept_review(plan, ReviewOutcome(decisions={}, was_interactive=True, unresolved=(diff.item_id,)))

        await job.apply()  # must not raise


@pytest.mark.asyncio
class TestAutomationEnvCannotResolveAnUnreproducibleItem:
    """`PKG-NG-AUTOMATION-ENV`: the map carries decisions and nothing else.

    An unreproducible item has two resolutions the map cannot tell apart from the outside —
    a permanent answer and an authored install snippet — and only one of them is expressible
    as a decision. Driven end to end rather than asserted on `_decisions_from_automation`,
    because what the article promises is about what the run leaves on disk.
    """

    async def test_a_permanent_answer_from_the_map_marks_the_item_and_writes_no_snippet(self) -> None:
        """H167 — the machine-specific mark is written and no snippet is: authoring one takes an
        editor, which the map has no way to stand in for.
        """
        context = _unresolved_job_context()
        job = _FakeUnreproducibleJob(context)
        diff = _unreproducible_diff("unreproducible:apt-no-candidate:brscan3")
        group = _unreproducible_group([_entry(diff.item_id, label=diff.label, action_label="resolve")])

        with (
            patch.dict("os.environ", {PACKAGE_REVIEW_AUTOMATION_ENV: json.dumps({diff.item_id: "skip_always"})}),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            outcome = await review_items([group], console=_non_interactive_console(), ui=MagicMock(), **HOSTS)

        decision_list.assert_not_called()
        assert outcome.decisions == {diff.item_id: Decision.SKIP_ALWAYS}
        assert outcome.snippets == {}

        job.accept_review(PackagePlan(manager="fake", diffs=(diff,), groups=(group,)), outcome)
        await job.apply()

        written = [call.args[0] for call in context.source.run_command.call_args_list]  # pyright: ignore[reportAttributeAccessIssue]
        assert any("mv --force" in cmd and "fake.decisions" in cmd for cmd in written)
        assert not any("package-snippets" in cmd and "mv --force" in cmd for cmd in written)


def _pin_removal_group(entries: Sequence[ReviewEntry]) -> ReviewGroup:
    return ReviewGroup(
        manager="apt",
        action=REPO_REMOVAL_REVIEW_ACTION,
        title="Delete apt pin files atlas no longer has",
        entries=tuple(entries),
    )


@pytest.mark.asyncio
class TestRemovalGroupContent:
    """A deletion screen shows the file it offers to delete, not only its name."""

    @staticmethod
    def _run(group: ReviewGroup) -> Any:
        console, out = captured_console(terminal=True)
        screen = _fake_prompt(ask_return={entry.item_id: "skip_once" for entry in group.entries})
        return (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen),
            console,
            out,
        )

    async def test_a_pin_file_is_printed_whole_under_the_machine_that_holds_it(self) -> None:
        """H37, H66 — a pin offered for deletion is printed whole, titled with the machine that holds it."""
        entry = ReviewEntry(
            item_id="apt:pin:99-vendor.pref",
            label="99-vendor.pref",
            action_label="delete pin file",
            content="Package: *\nPin: origin vendor.example.com\nPin-Priority: 900\n",
        )
        isatty, screen, console, _out = self._run(_pin_removal_group([entry]))

        with isatty, screen as decision_list:
            await review_items([_pin_removal_group([entry])], console=console, ui=MagicMock(), **HOSTS)

        printed = _screens(decision_list)
        assert "Pin-Priority: 900" in printed
        assert "origin vendor.example.com" in printed
        assert "On nomad" in printed
        assert "the target" not in printed

    async def test_an_entry_with_no_content_prints_no_panel(self) -> None:
        """A repository deletion carries its URLs in the detail line, so the screen it shares
        with the pin files must not grow an empty block for it."""
        entry = ReviewEntry(item_id="apt:source:vendor.list", label="vendor.list (list)", action_label="delete")
        group = _pin_removal_group([entry])
        isatty, screen, console, _out = self._run(group)

        with isatty, screen as decision_list:
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        # Its name, and nothing else: no panel where there is no file body to show.
        assert "vendor.list (list)" in _screens(decision_list)
        assert "╭" not in _screens(decision_list)

    async def test_a_bracketed_pin_body_renders_without_markup_error(self) -> None:
        entry = ReviewEntry(
            item_id="apt:pin:99-vendor.pref",
            label="99-vendor.pref",
            action_label="delete pin file",
            content="Package: [bold red]not-markup[/]\n",
        )
        group = _pin_removal_group([entry])
        isatty, screen, console, _out = self._run(group)

        with isatty, screen as decision_list:
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        assert "[bold red]not-markup[/]" in _screens(decision_list)

    async def test_ctrl_c_at_a_deletion_screen_aborts_the_whole_sync(self) -> None:
        """H152 — a deletion screen goes through the same `_ask_about_one_item` as the
        collateral one, so Ctrl-C here must end the sync and name the file rather than be
        read as declining this one deletion and moving on to the next file.
        """
        console, _out = captured_console(terminal=True)
        group = _pin_removal_group(
            [
                ReviewEntry(
                    item_id="apt:pin:99-vendor.pref",
                    label="99-vendor.pref",
                    action_label="delete pin file",
                    content="Package: *\nPin-Priority: 900\n",
                ),
                ReviewEntry(item_id="apt:pin:98-other.pref", label="98-other.pref", action_label="delete pin file"),
            ]
        )
        ui = MagicMock()
        screen = _fake_prompt(ask_return=None)

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
            pytest.raises(SyncAbortedByUser, match=r"99-vendor\.pref"),
        ):
            await review_items([group], console=console, ui=ui, **HOSTS)

        # The second file is never reached, and neither deletion is answered.
        assert decision_list.call_count == 1
        assert "98-other.pref" not in _screens(decision_list)
        ui.resume.assert_called_once()


def _config_group(action: str, entries: Sequence[ReviewEntry]) -> ReviewGroup:
    return ReviewGroup(
        manager="apt",
        action=action,
        title=f"{action.capitalize()} apt configuration files",
        overwrites_authored_content=action == "change",
        entries=tuple(entries),
    )


_TARGET_CONF = 'Acquire::http::Proxy "none";\nAPT::Install-Recommends "1";\n'
_SOURCE_CONF = 'Acquire::http::Proxy "none";\nAPT::Install-Recommends "0";\nAPT::Get::Show-Versions "1";\n'


@pytest.mark.asyncio
class TestConfigFileScreens:
    """`PKG-FR-APTCONF`: an apt config file is shown, not named by digest — a change as a
    side-by-side diff, an add or delete whole — and asked about one file at a time."""

    @staticmethod
    async def _printed(group: ReviewGroup, *, width: int = 200) -> tuple[str, MagicMock]:
        """Every question screen's title and body, in order. The file belongs to the question
        screen (ruled by the user), so nothing about it may reach the console above it."""
        console, out = captured_console(width=width, terminal=True)
        screen = _fake_prompt(ask_return={entry.item_id: "skip_once" for entry in group.entries})
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)
        assert not out.getvalue().strip(), out.getvalue()
        screens = [f"{c.args[0]}\n{c.kwargs.get('body') or ''}" for c in decision_list.call_args_list]
        return "\n".join(screens), decision_list

    async def test_a_changed_file_is_a_side_by_side_diff_with_the_target_on_the_left(self) -> None:
        """C187 — both machines' lines, aligned: the unchanged line on both sides, the
        changed one as `-` beside `+`, the source-only line as `+` opposite nothing."""
        entry = ReviewEntry(
            item_id="apt:config:95-local.conf",
            label="95-local.conf",
            action_label="update",
            versions=(_TARGET_CONF, _SOURCE_CONF),
        )

        printed, _ = await self._printed(_config_group("change", [entry]))

        lines = printed.splitlines()
        header = next(line for line in lines if "On nomad now" in line)
        assert header.index("On nomad now") < header.index("On atlas")
        changed = next(line for line in lines if '-APT::Install-Recommends "1";' in line)
        assert changed.index("-APT::Install") < changed.index('+APT::Install-Recommends "0";')
        assert any('+APT::Get::Show-Versions "1";' in line for line in lines)
        assert sum('Acquire::http::Proxy "none";' in line for line in lines) == 1
        assert "sha256" not in printed

    async def test_a_narrow_terminal_gets_a_unified_diff(self) -> None:
        """C188 — two halves of a narrow screen fold every line, so it is one column."""
        entry = ReviewEntry(
            item_id="apt:config:95-local.conf",
            label="95-local.conf",
            action_label="update",
            versions=(_TARGET_CONF, _SOURCE_CONF),
        )

        printed, _ = await self._printed(_config_group("change", [entry]), width=80)

        assert "--- On nomad now" in printed
        assert "+++ On atlas" in printed
        assert '-APT::Install-Recommends "1";' in printed
        assert '+APT::Install-Recommends "0";' in printed

    async def test_versions_differing_only_in_a_trailing_newline_say_so(self) -> None:
        entry = ReviewEntry(
            item_id="apt:config:95-local.conf",
            label="95-local.conf",
            action_label="update",
            versions=(_TARGET_CONF, _TARGET_CONF.rstrip("\n")),
        )

        printed, _ = await self._printed(_config_group("change", [entry]))

        assert "differ only in line endings, a trailing newline or a credential" in printed

    @pytest.mark.parametrize(("action", "holder"), [("install", "atlas"), ("remove", "nomad")])
    async def test_an_added_or_deleted_file_is_printed_whole_under_the_machine_holding_it(
        self, action: str, holder: str
    ) -> None:
        """C189 — an add shows the source's file, a delete the target's."""
        entry = ReviewEntry(
            item_id="apt:config:95-local.conf", label="95-local.conf", action_label=action, content=_SOURCE_CONF
        )

        printed, _ = await self._printed(_config_group(action, [entry]))

        assert 'APT::Get::Show-Versions "1";' in printed
        assert f"On {holder}" in printed

    async def test_each_file_is_asked_about_right_after_it_is_shown(self) -> None:
        """C190 — one question per file, not one screen for all of them."""
        entries = [
            ReviewEntry(
                item_id=f"apt:config:{name}", label=name, action_label="update", versions=(_TARGET_CONF, _SOURCE_CONF)
            )
            for name in ("95-local.conf", "96-other.conf")
        ]

        printed, decision_list = await self._printed(_config_group("change", entries))

        assert decision_list.call_count == 2
        assert "Update 95-local.conf on nomad?" in printed
        assert "Update 96-other.conf on nomad?" in printed

    async def test_a_bracketed_line_renders_without_markup_error(self) -> None:
        entry = ReviewEntry(
            item_id="apt:config:95-local.conf",
            label="95-local.conf",
            action_label="update",
            versions=("[bold red]old[/]\n", "[bold red]new[/]\n"),
        )

        printed, _ = await self._printed(_config_group("change", [entry]))

        assert "[bold red]old[/]" in printed
        assert "[bold red]new[/]" in printed


_SECRET_URL = "https://bearer:s3cr3t-token@packages.example.com/apt"
_SAFE_URL = "https://***@packages.example.com/apt"


@pytest.mark.asyncio
class TestCredentialsInPrintedFileBodies:
    """`PKG-FR-CREDENTIAL-PRIVACY`: a whole file body a question prints is printed redacted.

    A private PPA or a commercial repository carries its credential inside its own address,
    and these two bodies reach the terminal without passing any other redaction exit
    (ADR-021).
    """

    @staticmethod
    async def _printed(group: ReviewGroup) -> str:
        console, _out = captured_console(terminal=True)
        screen = _fake_prompt(ask_return={entry.item_id: "skip_once" for entry in group.entries})

        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch("pcswitcher.jobs.packages.review.decision_list", return_value=screen) as decision_list,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)
        return _screens(decision_list)

    async def test_neither_version_of_a_conflicting_repository_shows_the_credential(self) -> None:
        """C37, J123."""
        entry = _conflict_entry(
            target_version=f"deb {_SECRET_URL} stable main\n", source_version=f"URIs: {_SECRET_URL}\n"
        )

        printed = await self._printed(_conflict_group([entry]))

        assert "s3cr3t-token" not in printed
        assert printed.count(_SAFE_URL) == 2

    async def test_a_pin_file_offered_for_deletion_shows_no_credential(self) -> None:
        """C116, J124."""
        entry = ReviewEntry(
            item_id="apt:pin:99-vendor.pref",
            label="99-vendor.pref",
            action_label="delete pin file",
            content=f"Package: *\nPin: origin {_SECRET_URL}\nPin-Priority: 900\n",
        )

        printed = await self._printed(_pin_removal_group([entry]))

        assert "s3cr3t-token" not in printed
        assert _SAFE_URL in printed


@pytest.mark.asyncio
class TestCredentialsInAReviewLine:
    """`PKG-FR-CREDENTIAL-PRIVACY`: an item's own line is withheld on the screen that prints
    it, not only in the value the line was built from.

    Driven through the non-interactive path, which is the one where this module renders a
    review line itself (`_render_group_panel`). An answered screen composes its rows in
    `decision_list`, which every test here stubs out, so the panel is where a rendered line
    can be read at all.
    """

    @staticmethod
    async def _printed(group: ReviewGroup) -> str:
        console, out = captured_console(width=200)

        with (
            patch.object(sys, "stdin", _mock_isatty(False)),
            patch("pcswitcher.jobs.packages.review.decision_list") as decision_list,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)

        decision_list.assert_not_called()
        return out.getvalue()

    async def test_a_credentialed_label_and_detail_reach_the_screen_withheld(self) -> None:
        """J122 — a review item naming a credentialed repository shows the address without its
        userinfo, in both the strings the user decides from.
        """
        group = ReviewGroup(
            manager="apt",
            action="install",
            title="Install apt packages on nomad?",
            entries=[
                ReviewEntry(
                    item_id="apt:package:vendor-tool",
                    label=f"vendor-tool ({_SECRET_URL})",
                    action_label="install",
                    detail=f"nomad would get it from {_SECRET_URL}",
                )
            ],
        )

        printed = await self._printed(group)

        assert "s3cr3t-token" not in printed
        assert printed.count(_SAFE_URL) == 2


_COLLATERAL_DETAIL = (
    "Installing sl on nomad would remove fortunes\n"
    "apt on nomad has fortunes marked as manually installed: something asked for it there directly, rather "
    "than it arriving as another package's dependency."
)
"""One collateral item's detail as `Collateral` composes it: the finding, then the ground that
protects this package."""


@pytest.mark.asyncio
class TestCollateralPromptWording:
    """`PKG-FR-COLLATERAL-MANUAL`'s prompt, in the user's language: what is protected, what the change does to it,
    what each of the three answers costs — and how far "stop" reaches."""

    @staticmethod
    async def _titles(selected: str = "skip_once") -> tuple[MagicMock, str]:
        console, out = captured_console(terminal=True)
        group = _collateral_group(
            [
                ReviewEntry(
                    item_id="apt:package:pkg-a",
                    label="fortunes",
                    action_label="remove",
                    detail=_COLLATERAL_DETAIL,
                    answer_hints=(
                        "install sl on nomad, so fortunes is removed as well",
                        "keep fortunes on nomad; sl will not be installed; will be asked again next sync",
                    ),
                )
            ]
        )
        with (
            patch.object(sys, "stdin", _mock_isatty(True)),
            patch(
                "pcswitcher.jobs.packages.review.decision_list",
                return_value=_fake_prompt(ask_return={"apt:package:pkg-a": selected}),
            ) as decision_list,
        ):
            await review_items([group], console=console, ui=MagicMock(), **HOSTS)
        return decision_list, out.getvalue()

    async def test_every_answer_names_the_machine_and_its_own_effect(self) -> None:
        """D22, H64, H91 — The act and skip sentences come from the ENTRY: they name the change that causes
        the collateral, which differs per item — an install here, a removal on the next
        screen — so no screen-wide legend could state them.
        """
        decision_list, _printed = await self._titles()

        options = {option.value: option for option in decision_list.call_args.kwargs["options"]}
        assert options["apply"].word == "remove"
        assert options["apply"].hint == "install sl on nomad, so fortunes is removed as well"
        assert options["skip_once"].word == "skip now"
        assert options["skip_once"].hint == (
            "keep fortunes on nomad; sl will not be installed; will be asked again next sync"
        )
        assert options["stop_sync"].word == "stop the sync"
        assert options["stop_sync"].hint == (
            "nothing more is changed on nomad; what earlier jobs already did stays done"
        )
        assert "the target" not in " ".join(option.hint for option in options.values())

    async def test_the_reason_is_the_item_own_and_the_review_adds_nothing(self) -> None:
        """H94 — Why the package is protected comes from the item: `Collateral.protected` is a union
        of the target's manual set and its marks, so a sentence composed here would be false
        about a package a mark alone protects.
        """
        decision_list, _printed = await self._titles()

        assert decision_list.call_args.kwargs["explanation"] == _COLLATERAL_DETAIL.split("\n")[1]

    async def test_the_screen_asks_this_package_own_case_above_the_legend(self) -> None:
        """#227 — the question is one package, so its title is that package's own case and the
        ground for it sits between the title and the keys, never as an annotation on a row
        the user has not answered yet.
        """
        decision_list, _printed = await self._titles()

        assert decision_list.call_args.args[0] == "Installing sl on nomad would remove fortunes"
        assert [row.detail for row in decision_list.call_args.kwargs["rows"]] == [""]

    async def test_stopping_names_the_package_and_the_machine_in_the_abort(self) -> None:
        """D26, H68 — the abort message names the package and the machine, never a role."""
        with pytest.raises(SyncAbortedByUser) as excinfo:
            await self._titles("stop_sync")

        assert str(excinfo.value) == (
            "fortunes on nomad would have been removed or downgraded; the whole sync was stopped in the package review"
        )


@pytest.mark.asyncio
class TestTheOrchestratorNamesBothMachines:
    """The reviewer is where the two hostnames enter the review, so it is the one place a
    missing name would turn every screen back into "the target"."""

    async def test_the_reviewer_is_built_with_both_machine_names(self) -> None:
        """H63 — both hostnames are required to build the reviewer; there is no default."""
        config = MagicMock(spec=Configuration)
        config.logging = MagicMock(file=10, tui=20, external=30)
        config.sync_jobs = {}
        config.job_configs = {}
        config.btrfs_snapshots = MagicMock(subvolumes=["@"])
        config.disk = MagicMock(preflight_minimum="10%")

        with patch("pcswitcher.orchestrator.get_local_hostname", return_value="atlas"):
            orchestrator = Orchestrator(target="nomad", config=config)
        # `run()` builds it, along with the console and the live UI it wraps; everything
        # after the construction reaches a machine, so only that first slice is exercised.
        with (
            patch("pcswitcher.orchestrator.setup_logging", side_effect=RuntimeError("stop after construction")),
            pytest.raises(RuntimeError, match="stop after construction"),
        ):
            await orchestrator.run()

        reviewer = orchestrator._reviewer  # pyright: ignore[reportPrivateUsage]
        assert isinstance(reviewer, TerminalUIReviewer)
        assert reviewer._source_hostname == "atlas"  # pyright: ignore[reportPrivateUsage]
        assert reviewer._target_hostname == "nomad"  # pyright: ignore[reportPrivateUsage]
