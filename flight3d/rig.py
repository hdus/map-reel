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

Camera rig of the 3D flight, pure NumPy (no QGIS, no Blender).

Used by blender_flight.py for the actual camera and by the plugin to draw
the camera path in the QGIS map, so both are always identical.
All coordinates are local metres (x east, y north).
"""

import math

import numpy as np


class Route:
    """Polyline with distance parametrisation."""

    def __init__(self, coords):
        route = np.array(coords, dtype=np.float64)
        seg = np.hypot(*np.diff(route, axis=0).T)
        keep = np.concatenate([[True], seg > 1e-6])
        self.xy = route[keep]
        self.cum = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(self.xy, axis=0).T))])
        self.length = float(self.cum[-1])

    def along(self, d):
        """Point(s) at distance d along the route."""
        d = np.clip(np.asarray(d, dtype=np.float64), 0, self.length)
        return np.interp(d, self.cum, self.xy[:, 0]), np.interp(d, self.cum, self.xy[:, 1])


def ease(t, kind):
    if kind == 'smooth':
        return t * t * (3 - 2 * t)
    if kind == 'smoother':
        return t * t * t * (t * (t * 6 - 15) + 10)
    return t


def frame_counts(fps, duration, hold_start, hold_end):
    n_hold0 = int(round(hold_start * fps))
    n_move = max(2, int(round(duration * fps)))
    n_hold1 = int(round(hold_end * fps))
    return n_hold0, n_move, n_hold1


def head_distances(length, fps, duration, hold_start, hold_end, easing):
    """Distance of the head along the route for every frame."""
    n_hold0, n_move, n_hold1 = frame_counts(fps, duration, hold_start, hold_end)
    n = n_hold0 + n_move + n_hold1
    return np.array([length * ease(min(max((i - n_hold0) / (n_move - 1), 0.0), 1.0), easing)
                     for i in range(n)])


def moving_average(a, k):
    if k <= 1:
        return a
    pad = np.pad(a, (k, k), mode='edge')
    ker = np.ones(2 * k + 1) / (2 * k + 1)
    return np.convolve(pad, ker, mode='same')[k:-k]


def clamp_to(x, y, rx_, ry_, max_d):
    """Soft limit of the distance to (rx_, ry_): max_d * tanh(d / max_d).
    Smooth (no kinks) and never larger than max_d."""
    dx, dy = x - rx_, y - ry_
    dd = np.hypot(dx, dy)
    if max_d <= 0:
        return rx_.copy(), ry_.copy()
    k = np.where(dd > 1e-9, max_d * np.tanh(dd / max_d) / np.maximum(dd, 1e-9), 1.0)
    return rx_ + dx * k, ry_ + dy * k


def chase_path(route, dists, fps, duration, cam):
    """Horizontal camera rig for the head positions dists.

    cam: distance, lookahead, smooth_seconds, lens (mm).
    Returns dict with tx, ty (look-at point), hdg (heading, radians from
    north), cx, cy (camera), sigma (smoothing length) and max_dev.

    A calm camera rig: the camera does not follow every wiggle of the route.
    1. The route is smoothed along its length (Gaussian). The smoothing
       length grows with the flight speed and the smoothing setting, but is
       at least about the camera distance.
    2. The look-at point and the viewing direction come from that smooth rig
       line. It may deviate from the real route only so far that the head of
       the trail stays well inside the picture.
    3. Position and direction are then smoothed over time.
    """
    length = route.length
    dist = float(cam['distance'])
    look = float(cam['lookahead'])
    smooth_s = float(cam.get('smooth_seconds', 1.5))
    smooth_f = max(1, int(round(smooth_s * fps)))
    n_move = max(2, int(round(duration * fps)))
    move_s = max(n_move / fps, 1e-6)
    speed = length / move_s                                      # route metres per video second
    sigma = float(np.clip(0.5 * speed * smooth_s, 0.75 * dist, 3.0 * dist))
    sigma = min(sigma, length / 4) if length > 0 else sigma
    step = max(2.0, sigma / 12)
    rs = np.arange(0.0, length + step, step)
    rx, ry = route.along(rs)
    half = int(np.ceil(3 * sigma / step))
    ker = np.exp(-0.5 * (np.arange(-half, half + 1) * step / sigma) ** 2)
    ker /= ker.sum()
    srx = np.convolve(np.pad(rx, half, mode='reflect', reflect_type='odd'), ker, mode='valid')
    sry = np.convolve(np.pad(ry, half, mode='reflect', reflect_type='odd'), ker, mode='valid')

    def rig_at(d):
        d = np.clip(d, 0, length)
        return np.interp(d, rs, srx), np.interp(d, rs, sry)

    def smoothed_route(sig):
        """Route smoothed along its length with a Gaussian of sigma sig metres."""
        st = max(1.0, sig / 12)
        d = np.arange(0.0, length + st, st)
        x, y = route.along(d)
        hw = int(np.ceil(3 * sig / st))
        kk = np.exp(-0.5 * (np.arange(-hw, hw + 1) * st / sig) ** 2)
        kk /= kk.sum()
        xs_ = np.convolve(np.pad(x, hw, mode='reflect', reflect_type='odd'), kk, mode='valid')
        ys_ = np.convolve(np.pad(y, hw, mode='reflect', reflect_type='odd'), kk, mode='valid')
        return lambda q: (np.interp(np.clip(q, 0, length), d, xs_), np.interp(np.clip(q, 0, length), d, ys_))

    ld = np.asarray(dists, dtype=np.float64) + look
    # Reference "near the route": lightly smoothed in SPACE (removes GPS noise
    # and tiny zigzags, keeps the bends). Smoothing in time would smear
    # kilometres of route at fast flights.
    near = smoothed_route(max(0.12 * dist, 4 * step))
    qx, qy = near(ld)
    # allowed distance of the look-at point from the route: the head (behind
    # the look-at point by `look`) must stay inside the picture
    hfov2 = math.atan(18.0 / float(cam.get('lens', 24)))          # half horizontal FOV, 36 mm sensor
    max_dev = max(0.0, 0.6 * math.tan(hfov2) * dist - look)
    max_dev = min(max_dev, 0.6 * dist)
    tx, ty = rig_at(ld)                                          # spatially smoothed rig point
    tx, ty = moving_average(tx, smooth_f), moving_average(ty, smooth_f)      # temporally smoothed
    short = max(1, smooth_f // 3)
    for _ in range(6):                                           # alternate: stay near, stay smooth
        tx, ty = clamp_to(tx, ty, qx, qy, max_dev)
        tx, ty = moving_average(tx, short), moving_average(ty, short)
    tx, ty = clamp_to(tx, ty, qx, qy, max_dev)                   # hard guarantee last

    # viewing direction = direction in which the calm look-at point moves
    vx, vy = np.gradient(tx), np.gradient(ty)
    ax, ay = rig_at(ld - sigma * 0.5)
    bx, by = rig_at(ld + sigma * 0.5)
    still = np.hypot(vx, vy) < 1e-3                              # holds: use the rig line direction
    vx, vy = np.where(still, bx - ax, vx), np.where(still, by - ay, vy)
    hdg = moving_average(np.unwrap(np.arctan2(vx, vy)), smooth_f)
    cx = tx - np.sin(hdg) * dist
    cy = ty - np.cos(hdg) * dist
    return {'tx': tx, 'ty': ty, 'hdg': hdg, 'cx': cx, 'cy': cy, 'sigma': sigma,
            'max_dev': max_dev, 'smooth_f': smooth_f}
