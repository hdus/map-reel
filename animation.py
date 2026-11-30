"""
Copyright 2026 Dr. Horst Duester

        begin                : 2026-08-12
        email                : horst.duester@kappasys.ch

/***************************************************************************
 *                                                                         *
 *   This program is free software; you can redistribute it and/or modify  *
 *   it under the terms of the GNU General Public License as published by  *
 *   the Free Software Foundation; either version 2 of the License, or     *
 *   (at your option) any later version.                                   *
 *                                                                         *
 ***************************************************************************/

Pure-Python zoom path computation (no QGIS dependency, unit-testable).
"""

import math

EASINGS = {
    'linear': lambda t: t,
    'smooth': lambda t: t * t * (3 - 2 * t),
    'smoother': lambda t: t * t * t * (t * (t * 6 - 15) + 10),
}


def compute_frames(start, target, end_width, aspect, fps, seconds,
                   hold_start=0.0, hold_end=0.0, easing='smooth',
                   reverse=False):
    """Compute the map extent for every frame of a zoom animation.

    start      -- (cx, cy, width) of the overview in map units
    target     -- (x, y) of the point to zoom to, same CRS
    end_width  -- map width at the end of the zoom, same units
    aspect     -- output height / output width
    Returns a list of (xmin, ymin, xmax, ymax).

    The width is interpolated logarithmically (constant perceived speed)
    and the centre moves in lockstep with the zoom, so the target keeps
    its relative screen position and ends up in the centre.
    """
    cx0, cy0, w0 = start
    tx, ty = target
    w1 = end_width
    ease = EASINGS[easing]

    n_hold0 = int(round(hold_start * fps))
    n_zoom = max(2, int(round(seconds * fps)))
    n_hold1 = int(round(hold_end * fps))

    lw0, lw1 = math.log(w0), math.log(w1)
    frames = []
    for i in range(n_hold0 + n_zoom + n_hold1):
        t = min(max((i - n_hold0) / (n_zoom - 1), 0.0), 1.0)
        e = ease(t)
        w = math.exp(lw0 + (lw1 - lw0) * e)
        if abs(w0 - w1) < 1e-9:
            f = e
        else:
            f = (w0 - w) / (w0 - w1)
        cx = cx0 + (tx - cx0) * f
        cy = cy0 + (ty - cy0) * f
        h = w * aspect
        frames.append((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2))

    if reverse:
        frames.reverse()
    return frames


# ---------------------------------------------------------------- route mode
def cumulative(coords):
    cum = [0.0]
    for (x0, y0), (x1, y1) in zip(coords, coords[1:]):
        cum.append(cum[-1] + math.hypot(x1 - x0, y1 - y0))
    return cum


def clean_coords(coords):
    """Drop consecutive duplicate vertices."""
    out = []
    for c in coords:
        if not out or c != out[-1]:
            out.append((float(c[0]), float(c[1])))
    return out


def point_at(coords, cum, d):
    """Point at distance d along the line and the index of the last full
    vertex before it."""
    if d <= 0:
        return coords[0], 0
    if d >= cum[-1]:
        return coords[-1], len(coords) - 1
    lo, hi = 0, len(cum) - 1
    while hi - lo > 1:                     # binary search
        mid = (lo + hi) // 2
        if cum[mid] <= d:
            lo = mid
        else:
            hi = mid
    seg = cum[hi] - cum[lo]
    f = (d - cum[lo]) / seg if seg else 0.0
    (x0, y0), (x1, y1) = coords[lo], coords[hi]
    return (x0 + (x1 - x0) * f, y0 + (y1 - y0) * f), lo


def partial_line(coords, cum, d):
    """Line from the start up to distance d."""
    pt, i = point_at(coords, cum, d)
    part = coords[:i + 1]
    if pt != part[-1]:
        part = part + [pt]
    return part


def _fit_extent(cx, cy, w, h, aspect):
    w = max(w, h / aspect)
    h = w * aspect
    return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)


def compute_route_frames(coords, aspect, fps, seconds, hold_start=0.0,
                         hold_end=0.0, easing='linear', camera='fit',
                         follow_width=1000.0, padding=0.1, smooth=1.0):
    """Frames for drawing a line progressively.

    coords        -- [(x, y), ...] in a projected CRS
    camera        -- 'fit' (whole route, static) or 'follow' (moves with head)
    follow_width  -- map width in map units for camera='follow'
    padding       -- relative margin around the route for camera='fit'
    smooth        -- camera smoothing window in seconds for camera='follow'
    Returns a list of (extent, distance) with extent=(xmin, ymin, xmax, ymax)
    and distance = drawn length along the route in map units.
    """
    coords = clean_coords(coords)
    if len(coords) < 2:
        raise ValueError('route needs at least two distinct vertices')
    cum = cumulative(coords)
    length = cum[-1]
    ease = EASINGS[easing]

    n_hold0 = int(round(hold_start * fps))
    n_move = max(2, int(round(seconds * fps)))
    n_hold1 = int(round(hold_end * fps))

    dists = []
    for i in range(n_hold0 + n_move + n_hold1):
        t = min(max((i - n_hold0) / (n_move - 1), 0.0), 1.0)
        dists.append(length * ease(t))

    if camera == 'fit':
        xs = [c[0] for c in coords]
        ys = [c[1] for c in coords]
        bw, bh = max(xs) - min(xs), max(ys) - min(ys)
        size = max(bw, bh / aspect, 1.0) * (1 + 2 * padding)
        extent = _fit_extent((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2,
                             size, bh * (1 + 2 * padding), aspect)
        return [(extent, d) for d in dists]

    # camera follows the head, smoothed with a moving average
    heads = [point_at(coords, cum, d)[0] for d in dists]
    k = max(0, int(round(smooth * fps / 2)))
    frames = []
    for i, d in enumerate(dists):
        lo, hi = max(0, i - k), min(len(heads), i + k + 1)
        cx = sum(h[0] for h in heads[lo:hi]) / (hi - lo)
        cy = sum(h[1] for h in heads[lo:hi]) / (hi - lo)
        frames.append((_fit_extent(cx, cy, follow_width, 0, aspect), d))
    return frames


def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def chain_lines(parts, max_starts=40):
    """Join several lines into one continuous route.

    Order and direction of the parts are chosen automatically (greedy:
    always continue with the nearest free line end), trying several start
    ends and keeping the chain with the smallest total gap. Gaps are bridged
    with a straight segment.
    Returns (coords, gaps) where gaps is a list of bridged gap lengths > 0.
    """
    parts = [clean_coords(p) for p in parts]
    parts = [p for p in parts if len(p) >= 2]
    if not parts:
        raise ValueError('no line with at least two vertices')
    if len(parts) == 1:
        return parts[0], []

    starts = [(i, flip) for i in range(len(parts)) for flip in (False, True)]
    if len(starts) > max_starts:
        # Route ends are usually far from the middle: try those first
        xs = [c[0] for p in parts for c in (p[0], p[-1])]
        ys = [c[1] for p in parts for c in (p[0], p[-1])]
        centre = (sum(xs) / len(xs), sum(ys) / len(ys))
        starts.sort(key=lambda s: -_dist(parts[s[0]][-1 if s[1] else 0], centre))
        starts = starts[:max_starts]

    best = None
    for start, flip in starts:
        route = list(reversed(parts[start])) if flip else list(parts[start])
        free = set(range(len(parts))) - {start}
        gaps = []
        total = 0.0
        while free:
            end = route[-1]
            j, rev, d = min(((k, r, _dist(end, parts[k][-1] if r else parts[k][0]))
                             for k in free for r in (False, True)),
                            key=lambda t: t[2])
            nxt = list(reversed(parts[j])) if rev else parts[j]
            route.extend(nxt[1:] if nxt[0] == end else nxt)
            if d > 0:
                gaps.append(d)
            total += d
            free.discard(j)
            if best is not None and total >= best[0]:
                break                       # cannot beat the best chain anymore
        else:
            if best is None or total < best[0]:
                best = (total, route, gaps)
    return best[1], best[2]


def intro_zoom_widths(far_width, handover_width, fps, seconds, hold_start, fade_frames):
    """Map widths of the 2D intro zoom before the 3D flight.

    The zoom does not brake: it starts gently (zero speed) and ends at a
    steady zoom rate, so the 3D camera can take over the motion. The last
    fade_frames frames are the cross-fade into Blender; the first of them
    shows handover_width (which must fit on the 3D terrain).
    Returns (widths, rate): rate is d ln(width)/dt in 1/s at the end
    (negative = zooming in), for Blender to continue the zoom.
    """
    n_hold = int(round(hold_start * fps))
    n_zoom = max(fade_frames + 2, int(round(seconds * fps)))
    lf = math.log(far_width)

    def g(s):                      # g(0)=0, g'(0)=0, g(1)=1, g'(1)=1: eases in, no braking
        return 2.0 * s * s - s * s * s

    s_fade = (n_zoom - fade_frames) / float(n_zoom - 1)          # first cross-fade frame
    le = lf + (math.log(handover_width) - lf) / g(s_fade)
    widths = [far_width] * n_hold
    widths += [math.exp(lf + (le - lf) * g(i / float(n_zoom - 1))) for i in range(n_zoom)]
    rate = (le - lf) * fps / float(n_zoom - 1)                    # g'(1) = 1
    return widths, rate
