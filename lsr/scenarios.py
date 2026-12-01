"""Worked topologies and the two-fault replay scenario."""

from __future__ import annotations

from typing import Dict

from .engine import Fault, LinkEvent
from .model import Link, Topology


def line_three() -> Topology:
    """A--B--C."""
    return Topology(["A", "B", "C"], [Link("A", "B"), Link("B", "C")])


def ring_four() -> Topology:
    """A 4-cycle."""
    return Topology(
        ["A", "B", "C", "D"],
        [Link("A", "B"), Link("B", "C"), Link("C", "D"), Link("D", "A")],
    )


def diamond() -> Topology:
    """A--B--C over a high-cost path, A--D--C over a cheap one.

    When A--D fails, traffic moves to A--B--C.  When A--D recovers, the first
    router to adopt the cheaper path can pull traffic towards a neighbour that
    still points back -- a transient forwarding loop.
    """
    return Topology(
        ["A", "B", "C", "D"],
        [Link("A", "B", 5), Link("B", "C", 1), Link("A", "D", 1), Link("D", "C", 1)],
    )


def cross_domain() -> Topology:
    """Two leaves behind a two-router backbone.

    ``r1`` borders leaf ``x``, ``r2`` borders leaf ``y``; ``r1--r2`` is the
    only cross-domain path.  Leaf hosts are reachable from elsewhere only via
    a summary route, so the summary must be produced exactly while its border
    can reach a non-border member and withdrawn as soon as it cannot.
    """
    return Topology(
        nodes=["r1", "r2", "x1", "x2", "y1", "y2"],
        links=[
            Link("r1", "r2"),
            Link("r1", "x1"),
            Link("x1", "x2"),
            Link("r2", "y1"),
            Link("y1", "y2"),
        ],
        domains={
            "bkb": ["r1", "r2"],
            "x": ["r1", "x1", "x2"],
            "y": ["r2", "y1", "y2"],
        },
        backbone="bkb",
    )


def cross_domain_two_fault() -> Fault:
    """The scripted local faults replayed by the CLI.

    Outage
        ``r1->r2`` down (r1 loses its half of the backbone link) and
        ``x1->r1`` down (x1 loses its half of the leaf uplink).
    Recovery
        Each link returns **one direction first**: ``r2->r1`` before
        ``r1->r2``, and ``r1->x1`` before ``x1->r1``.  While only one half of
        a link is back, that link must stay out of SPF, so the replay exposes
        "a link is only half restored" directly.
    """
    return Fault(
        name="cross-domain two-fault",
        outage=(
            LinkEvent("r1", "r2", "down"),
            LinkEvent("x1", "r1", "down"),
        ),
        recovery=(
            LinkEvent("r2", "r1", "up"),
            LinkEvent("r1", "x1", "up"),
            LinkEvent("r1", "r2", "up"),
            LinkEvent("x1", "r1", "up"),
        ),
    )


def diamond_single_fault() -> Fault:
    """The smallest loop story: one bidirectional link fails, then returns."""
    return Fault(
        name="diamond link flap",
        outage=(LinkEvent("A", "D", "down"),),
        recovery=(LinkEvent("D", "A", "up"), LinkEvent("A", "D", "up")),
    )


SCENARIOS: Dict[str, object] = {
    "line": line_three,
    "ring": ring_four,
    "diamond": diamond,
    "cross": cross_domain,
}
