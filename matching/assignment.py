"""Resolve only independently supported links that survive a competing batch assignment."""
from __future__ import annotations

from collections import defaultdict

Payment = tuple[str, str]
Scores = dict[int, dict[Payment, tuple[float, bool]]]


def _solve(weights: list[list[int]], blocked: tuple[int, int] | None = None) -> tuple[int, dict[int, int]]:
    """Rectangular Hungarian algorithm. Each row may also take a zero-value dummy column."""
    rows, cols = len(weights), len(weights[0])
    width = cols + rows
    u, v = [0] * (rows + 1), [0] * (width + 1)
    owner, previous = [0] * (width + 1), [0] * (width + 1)
    for row in range(1, rows + 1):
        owner[0] = row
        j = 0
        slack = [10**9] * (width + 1)
        visited = set()
        while owner[j]:
            visited.add(j)
            i = owner[j]
            delta, next_j = 10**9, 0
            for k in range(1, width + 1):
                if k in visited:
                    continue
                value = weights[i - 1][k - 1] if k <= cols and (i - 1, k - 1) != blocked else 0
                cost = -value - u[i] - v[k]
                if cost < slack[k]:
                    slack[k], previous[k] = cost, j
                if slack[k] < delta:
                    delta, next_j = slack[k], k
            for k in range(width + 1):
                if k in visited:
                    u[owner[k]] += delta
                    v[k] -= delta
                else:
                    slack[k] -= delta
            j = next_j
        while j:
            owner[j] = owner[previous[j]]
            j = previous[j]
    chosen = {
        i - 1: j - 1 for j, i in enumerate(owner[1:cols + 1], 1)
        if i and (i - 1, j - 1) != blocked and weights[i - 1][j - 1]
    }
    return sum(weights[i][j] for i, j in chosen.items()), chosen


def assign_payments(scores: Scores) -> dict[int, Payment]:
    """Require a five-point margin when different transactions compete for a payment."""
    bidders = defaultdict(set)
    for line, options in scores.items():
        for payment in options:
            bidders[payment].add(line)
    remaining = set(scores)
    result = {}
    while remaining:
        group = {remaining.pop()}
        queue = list(group)
        payments: set[Payment] = set()
        while queue:
            for payment in scores[queue.pop()].keys() - payments:
                payments.add(payment)
                additions = bidders[payment] - group
                queue.extend(additions)
                group.update(additions)
        remaining -= group
        # Options exclusive to one card line are interchangeable for the rest
        # of the batch. Keep its strongest one so another photo of the same
        # purchase cannot erase the margin. Break exact ties by stable file ID.
        for line in group:
            options = scores[line]
            exclusive = [p for p in options if len(bidders[p]) == 1]
            if len(exclusive) > 1:
                best = min(exclusive, key=lambda p: (-options[p][0], not options[p][1], p))
                payments.difference_update(p for p in exclusive if p != best)
        # Bound worst-case work for pathological batches of repeated identical charges.
        if len(group) > 40 or len(payments) > 100:
            continue
        lines, columns = sorted(group), sorted(payments)
        # No match is worth 60 points. Two weak alternatives cannot displace a strong link.
        matrix = [[max(0, round(scores[i].get(p, (0, False))[0] * 1000) - 600)
                   for p in columns] for i in lines]
        optimum, chosen = _solve(matrix)
        for i, j in chosen.items():
            alternate, _ = _solve(matrix, (i, j))
            if optimum - alternate >= 50:
                result[lines[i]] = columns[j]
    return result
