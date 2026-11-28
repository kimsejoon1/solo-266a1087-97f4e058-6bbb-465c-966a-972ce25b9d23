"""Pure ownership/merge logic.

The engine never touches the database.  It takes an immutable snapshot of the
current env state for one (deployment, container) pair plus one submission and
returns a *plan*: the per-variable changes, any conflicts, and the state that
would result from applying the whole submission atomically.

Ownership rules
---------------
* Every submission is a complete literal env declaration for the container.
* A variable value is stored once and may have several managers.  All managers
  of a variable always agree on its value.
* Declaring a variable with the value already in place adds the submitter as a
  co-manager (``join``).
* Omitting a variable that the submitter managed removes the submitter from
  its managers (``release``); the value is deleted only when the last manager
  leaves (``delete``).
* Changing the value of a variable that someone else co-manages requires the
  variable to be listed in ``takeovers``; after a successful takeover the
  submitting tool is the sole manager.
* If any variable still needs a takeover that was not requested, the whole
  submission is rejected (``applicable == False``) and nothing is applied.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.models import Submission


@dataclass(frozen=True)
class Entry:
    """The value of one env variable and the set of tools managing it."""

    value: str
    managers: frozenset[str]


@dataclass(frozen=True)
class Change:
    """One variable affected by a submission, in preview/result form."""

    variable: str
    action: str  # create | update | takeover | join | release | delete
    previous_value: str | None
    value: str | None
    previous_managers: tuple[str, ...]
    managers: tuple[str, ...]


@dataclass(frozen=True)
class Conflict:
    variable: str
    managers: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    changes: tuple[Change, ...]
    conflicts: tuple[Conflict, ...]
    state: dict[str, Entry]
    applicable: bool

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


def _sorted_managers(managers: frozenset[str] | set[str]) -> tuple[str, ...]:
    return tuple(sorted(managers))


def compute_plan(state: dict[str, Entry], submission: Submission) -> Plan:
    """Work out the effect of one full submission against ``state``.

    When conflicts exist the plan is not applicable: no changes are reported
    and the resulting state is the untouched input state, mirroring the
    all-or-nothing behaviour of submission/confirmation.
    """

    tool = submission.tool
    working: dict[str, Entry] = {
        name: Entry(entry.value, frozenset(entry.managers))
        for name, entry in state.items()
    }
    declared = set(submission.env)
    takeovers = set(submission.takeovers)

    changes: list[Change] = []
    conflicts: list[Conflict] = []

    for name in sorted(declared):
        new_value = submission.env[name]
        current = working.get(name)

        # A brand new variable, or (defensively) an unowned orphan row.
        if current is None or not current.managers:
            working[name] = Entry(new_value, frozenset({tool}))
            changes.append(
                Change(
                    variable=name,
                    action="create",
                    previous_value=None,
                    value=new_value,
                    previous_managers=(),
                    managers=(tool,),
                )
            )
            continue

        others = current.managers - {tool}

        if new_value != current.value:
            if others and name not in takeovers:
                # List the other parties whose variable this submission would
                # overwrite; they are exactly the managers a takeover removes.
                conflicts.append(Conflict(name, _sorted_managers(others)))
                continue
            action = "takeover" if others else "update"
            working[name] = Entry(new_value, frozenset({tool}))
            changes.append(
                Change(
                    variable=name,
                    action=action,
                    previous_value=current.value,
                    value=new_value,
                    previous_managers=_sorted_managers(current.managers),
                    managers=(tool,),
                )
            )
        elif name in takeovers and others:
            # Same value, but an explicit takeover makes the submitter sole
            # manager and removes the other tools.
            working[name] = Entry(new_value, frozenset({tool}))
            changes.append(
                Change(
                    variable=name,
                    action="takeover",
                    previous_value=current.value,
                    value=new_value,
                    previous_managers=_sorted_managers(current.managers),
                    managers=(tool,),
                )
            )
        elif others and tool not in current.managers:
            # Same value: joint management, no takeover needed.
            new_managers = current.managers | {tool}
            working[name] = Entry(new_value, frozenset(new_managers))
            changes.append(
                Change(
                    variable=name,
                    action="join",
                    previous_value=current.value,
                    value=new_value,
                    previous_managers=_sorted_managers(current.managers),
                    managers=_sorted_managers(new_managers),
                )
            )
        # else: already managed with the same value -> unchanged.

    # Variables absent from this full declaration are released by this tool.
    for name in sorted(set(state) - declared):
        current = working.get(name)
        if current is None or tool not in current.managers:
            continue
        remaining = current.managers - {tool}
        if remaining:
            working[name] = Entry(current.value, frozenset(remaining))
            changes.append(
                Change(
                    variable=name,
                    action="release",
                    previous_value=current.value,
                    value=current.value,
                    previous_managers=_sorted_managers(current.managers),
                    managers=_sorted_managers(remaining),
                )
            )
        else:
            del working[name]
            changes.append(
                Change(
                    variable=name,
                    action="delete",
                    previous_value=current.value,
                    value=None,
                    previous_managers=_sorted_managers(current.managers),
                    managers=(),
                )
            )

    if conflicts:
        return Plan(
            changes=(),
            conflicts=tuple(sorted(conflicts, key=lambda c: c.variable)),
            state=dict(state),
            applicable=False,
        )

    changes.sort(key=lambda change: change.variable)
    return Plan(
        changes=tuple(changes),
        conflicts=(),
        state=working,
        applicable=True,
    )
