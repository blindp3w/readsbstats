"""Tests for the LTTB visual downsampling helper."""

from __future__ import annotations

import math
import random

import pytest

from readsbstats.downsample import lttb_indices


def test_short_input_returns_all_indices():
    points = [(0.0, 0.0), (1.0, 1.0)]
    assert lttb_indices(points, 10) == [0, 1]


def test_target_zero_or_one_short_circuits():
    points = [(i, i) for i in range(100)]
    # Trivial targets bypass LTTB and return every index — the algorithm
    # is undefined for target <= 2 because it can't form a bucket.
    assert lttb_indices(points, 0) == list(range(100))
    assert lttb_indices(points, 1) == list(range(100))


def test_target_two_keeps_the_two_ends():
    assert lttb_indices([(float(i), 0.0) for i in range(50)], 2) == [0, 49]


def test_empty_input_returns_empty():
    # n == 0 hits the `target >= n` short-circuit (range(0)) — no IndexError,
    # no division by zero.
    assert lttb_indices([], 500) == []


def test_negative_target_returns_all_indices():
    # A negative target trips the `target <= 2` guard and degrades to "no
    # downsampling" rather than computing a negative bucket_size and crashing.
    points = [(i, i) for i in range(20)]
    assert lttb_indices(points, -5) == list(range(20))
    assert lttb_indices([], -5) == []


def test_target_equals_input_size_returns_all():
    points = [(i, i) for i in range(50)]
    assert lttb_indices(points, 50) == list(range(50))


def test_target_exceeds_input_size_returns_all():
    points = [(i, i) for i in range(10)]
    assert lttb_indices(points, 1000) == list(range(10))


def test_output_length_matches_target():
    points = [(i, math.sin(i / 10.0)) for i in range(1000)]
    out = lttb_indices(points, 100)
    assert len(out) == 100


def test_output_indices_monotone_increasing():
    points = [(i, math.sin(i / 10.0)) for i in range(1000)]
    out = lttb_indices(points, 100)
    assert all(b > a for a, b in zip(out, out[1:])), (
        f"indices not monotone: {out}"
    )


def test_first_and_last_indices_always_preserved():
    points = [(i, random.random()) for i in range(500)]
    out = lttb_indices(points, 50)
    assert out[0] == 0
    assert out[-1] == 499


def test_single_spike_in_middle_survives_downsampling():
    """LTTB's triangle-area metric must pick the spike index in
    whichever bucket it lands in — that's the point of the algorithm."""
    n = 1000
    spike_idx = 500
    points = [(i, 0.0) for i in range(n)]
    points[spike_idx] = (spike_idx, 100.0)

    out = lttb_indices(points, 50)
    assert spike_idx in out, (
        f"spike at index {spike_idx} was dropped during downsampling: "
        f"output={out}"
    )


def test_all_indices_within_input_range():
    points = [(i, math.cos(i / 5.0)) for i in range(200)]
    out = lttb_indices(points, 30)
    assert all(0 <= idx < 200 for idx in out)


@pytest.mark.parametrize("n,target", [
    (5,   4),
    (10,  8),
    (100, 99),
    (502, 500),
    (1000, 999),
])
def test_boundary_alignment_never_produces_out_of_range_index(n, target):
    """Audit 2026-06-01 S regression: with `target` close to `n`, the
    bucket-empty guard at line 56-57 used to allow `cur_end > n`, and the
    default `best_idx = cur_start` could equal `n`. Downstream callers
    indexing `points[best_idx]` would then crash. Lock both:
      * No IndexError raised by lttb_indices itself.
      * Every returned index is in [0, n).
    """
    points = [(i, math.sin(i / 7.0)) for i in range(n)]
    out = lttb_indices(points, target)
    assert all(0 <= idx < n for idx in out), (
        f"out-of-range index for n={n} target={target}: {out}"
    )


def _reference_lttb(points, target):
    """Independent LTTB: identical bucket/edge conventions as downsample.py,
    but the triangle area is the textbook shoelace form
    |ax(by-cy) + bx(cy-ay) + cx(ay-by)| (A2612-46.2)."""
    n = len(points)
    if target >= n or target <= 2 or n <= 2:
        return list(range(n))
    bucket_size = (n - 2) / (target - 2)
    out = [0]
    a = 0
    for i in range(target - 2):
        next_start = int((i + 1) * bucket_size) + 1
        next_end = min(int((i + 2) * bucket_size) + 1, n)
        if next_end <= next_start:
            next_end = min(next_start + 1, n)
        cx = sum(points[k][0] for k in range(next_start, next_end)) / (next_end - next_start)
        cy = sum(points[k][1] for k in range(next_start, next_end)) / (next_end - next_start)
        cur_start = int(i * bucket_size) + 1
        cur_end = min(int((i + 1) * bucket_size) + 1, n)
        if cur_end <= cur_start:
            cur_end = min(cur_start + 1, n)
        ax, ay = points[a]
        best_idx = min(cur_start, n - 1)
        best_area = -1.0
        for k in range(cur_start, cur_end):
            bx, by = points[k]
            area = abs(ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
            if area > best_area:
                best_area = area
                best_idx = k
        out.append(best_idx)
        a = best_idx
    out.append(n - 1)
    return out


@pytest.mark.parametrize("seed,n,target", [
    (1, 500, 40),
    (2, 1000, 100),
    (3, 777, 25),
    (4, 300, 150),
])
def test_selection_matches_shoelace_reference_with_large_y_offset(seed, n, target):
    """A2612-46.2: the in-code area expression must equal the standard
    triangle area. A large y offset makes a sign slip such as
    (avg_y + ay) pick very different points than the reference."""
    rng = random.Random(seed)
    points = [(float(i), 10000.0 + rng.gauss(0, 5.0)) for i in range(n)]
    assert lttb_indices(points, target) == _reference_lttb(points, target)
