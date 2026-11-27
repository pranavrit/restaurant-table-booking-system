"""
Chooses the best dining table for a reservation.
Picks the smallest table that fits the party to save larger tables for bigger groups,
and handles combining adjacent tables when a single table is not big enough.
"""

# Allows modern Python typing
from __future__ import annotations

# Import Table data class and natural label sorter
from ..domain import Table, label_key

# Maximum number of tables that can be pushed together for one group
MAX_COMBINED = 4


def _cliques(tables: list[Table]) -> list[tuple[Table, ...]]:
    """Generates all possible combinations of tables that are marked combinable with each other."""
    # Sort tables in natural order (T1, T2, T3...)
    ordered = sorted(tables, key=lambda t: label_key(t.label))
    # List to store valid table groups
    found: list[tuple[Table, ...]] = []

    # Recursive helper function to find compatible table clusters
    def extend(current: list[Table], start: int) -> None:
        # If we have at least one table in our cluster, record it
        if current:
            found.append(tuple(current))
        # Stop combining if we hit the maximum allowed limit
        if len(current) == MAX_COMBINED:
            return
        # Try adding remaining tables that are combinable with all members in current group
        for i in range(start, len(ordered)):
            candidate = ordered[i]
            if all(candidate.id in member.combinable for member in current):
                extend(current + [candidate], i + 1)

    # Start recursion with an empty set of tables
    extend([], 0)
    return found


def set_fits(chosen: tuple[Table, ...] | list[Table], party: int, exception: bool = False) -> bool:
    """
    Checks if a group of tables satisfies party size requirements (SRS FR-016).
    The party size must not be smaller than the minimum or larger than the maximum seats.
    """
    # Convert input to a plain list
    chosen = list(chosen)
    # An empty selection fits no one
    if not chosen:
        return False
    # If using multiple tables, ensure every table is combinable with every other table in the group
    if len(chosen) > 1 and not all(b.id in a.combinable for a in chosen for b in chosen if a is not b):
        return False
    # Prevent wasting seats: party size must meet the combined minimum seat capacity
    if sum(t.min_seats for t in chosen) > party:
        return False
    # Normal bookings must fit within total maximum seats; manager exceptions can exceed it
    return exception or sum(t.max_seats for t in chosen) >= party


class TableSelector:
    """Strategy class that selects the most efficient table or combined table set."""

    @staticmethod
    def exception_sets(party: int, tables: list[Table]) -> list[tuple[Table, ...]]:
        """Finds the largest possible table combinations for a manager exception booking."""
        # Find all valid table combinations that can hold this party size
        options = [c for c in _cliques(tables) if set_fits(c, party, exception=True)]
        if not options:
            return []
        # Sort options: most seats first, then fewest tables, then lowest table labels
        options.sort(key=lambda c: (-sum(t.max_seats for t in c), len(c), [label_key(t.label) for t in c]))
        # Get the largest seat count found
        best = sum(t.max_seats for t in options[0])
        # Return only the combinations that provide this maximum seating capacity
        return [c for c in options if sum(t.max_seats for t in c) == best]

    @staticmethod
    def select(party: int, tables: list[Table], exception: bool = False) -> tuple[Table, ...] | None:
        """
        Picks the optimal table or combination (SRS FR-017).
        Picks the fewest total seats first (to avoid wasting capacity), then the lowest table label.
        """
        # Find all table groups that properly fit the party size
        options = [c for c in _cliques(tables) if set_fits(c, party)]
        if options:
            # Pick the group with the fewest maximum seats, then lowest label (e.g. T1 before T2)
            return min(
                options,
                key=lambda c: (sum(t.max_seats for t in c), len(c), [label_key(t.label) for t in c]),
            )
        # If no regular table fits and this is a manager exception, pick the best oversized set
        if exception:
            options = [c for c in _cliques(tables) if set_fits(c, party, exception=True)]
            if options:
                return min(
                    options,
                    key=lambda c: (-sum(t.max_seats for t in c), len(c), [label_key(t.label) for t in c]),
                )
        # No suitable tables found
        return None