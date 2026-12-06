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

Asynchronous frame renderer: renders one extent after the other without
blocking the QGIS GUI and draws an optional overlay (route line, marker)
on top of every frame.

Stable mode (default). Rendering every frame with QGIS makes tiles,
symbols and labels jitter by a pixel or jump from frame to frame. Instead,
the frames are planned in groups whose map scales differ by at most a
factor of RATIO; each group gets one "master" image covering all its
frames at the resolution of its most zoomed-in frame. Every frame is cut
out of its master with sub-pixel accuracy, so zooming and panning are
perfectly smooth. Consecutive groups overlap by FADE_FRAMES frames, in
which the two masters are cross-faded.
"""

import math
import os

from qgis.core import QgsMapRendererParallelJob, QgsMapSettings, QgsRectangle
from qgis.PyQt.QtCore import QObject, QPointF, QRectF, QSize, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QImage, QPainter, QPainterPath, QPen

from .compat import (ANTIALIAS, IMG_ARGB32, KEEP_ASPECT_IGNORE, NO_BRUSH, ROUND_CAP, ROUND_JOIN,
                     SMOOTH_PIXMAP, SMOOTH_SCALE)

RATIO = 2.0              # max. scale range of the frames of one master
FADE_FRAMES = 8          # cross-fade between consecutive masters
MAX_MASTER_SIDE = 8192   # pixels
MAX_MASTER_PIXELS = 40e6


def plan_masters(frames, size, ratio=RATIO, fade=FADE_FRAMES,
                 max_side=MAX_MASTER_SIDE, max_pixels=MAX_MASTER_PIXELS):
    """Group consecutive frames (extents) for master images.

    Returns [(first, last), ...] frame index ranges. Within a group the map
    scale varies by at most `ratio` and the union of the extents, at the
    resolution of the most zoomed-in frame, fits into a master of at most
    max_side × max_side and max_pixels. Consecutive groups overlap by up to
    `fade` frames (for the cross-fade); a frame is in at most two groups."""
    w_px = float(size[0])
    n = len(frames)
    groups = []
    i = 0
    while i < n:
        fmin = fmax = (frames[i][2] - frames[i][0]) / w_px
        u = list(frames[i])
        j = i
        while j + 1 < n:
            e = frames[j + 1]
            f = (e[2] - e[0]) / w_px
            lo, hi = min(fmin, f), max(fmax, f)
            uu = [min(u[0], e[0]), min(u[1], e[1]), max(u[2], e[2]), max(u[3], e[3])]
            wpx, hpx = (uu[2] - uu[0]) / lo, (uu[3] - uu[1]) / lo
            if hi / lo > ratio or max(wpx, hpx) > max_side or wpx * hpx > max_pixels:
                break
            fmin, fmax, u, j = lo, hi, uu, j + 1
        groups.append((i, j))
        if j >= n - 1:
            break
        # overlap for the cross-fade, but a frame never belongs to more than two groups
        prev_end = groups[-2][1] if len(groups) > 1 else -1
        i = max(j - fade + 1, prev_end + 1, i + 1)
    return groups


class FrameRenderer(QObject):
    progress = pyqtSignal(int, int)      # done, total
    finished = pyqtSignal(bool, str)     # ok, message

    def __init__(self, layers, crs, size, frames, out_dir, background=None,
                 overlays=None, style=None, parent=None, stable=True):
        """frames:   list of (xmin, ymin, xmax, ymax) in crs.
        overlays: None or one dict per frame with optional keys
                  'line' -> [(x, y), ...] drawn part of the route,
                  'point' -> (x, y) marker position.
        style:    dict with optional keys
                  'line_color' (QColor), 'line_width' (px),
                  'ghost' -> [(x, y), ...] full route drawn faintly,
                  'marker_color' (QColor), 'marker_size' (px, 0 = none)."""
        super().__init__(parent)
        self.frames = frames
        self.overlays = overlays
        self.style = style or {}
        self.out_dir = out_dir
        self._job = None
        self._i = 0
        self._raw_extent = None
        self._raw_image = None
        self._cancelled = False
        self.size = (int(size[0]), int(size[1]))
        self.stable = stable
        self._groups = plan_masters(frames, self.size) if stable else []
        self._masters = {}        # group index -> (image, extent, units per pixel)
        self._pending = None      # group index of the master being rendered

        self.ms = QgsMapSettings()
        self.ms.setLayers(layers)
        self.ms.setDestinationCrs(crs)
        self.ms.setOutputSize(QSize(size[0], size[1]))
        self.ms.setBackgroundColor(background or QColor('white'))
        self._dpi = self.ms.outputDpi()

    # -- public -----------------------------------------------------------
    def start(self):
        self._i = 0
        self._cancelled = False
        self._next()

    def cancel(self):
        self._cancelled = True
        if self._job is not None:
            self._job.cancelWithoutBlocking()

    def frame_path(self, i):
        return os.path.join(self.out_dir, 'frame_{:04d}.png'.format(i))

    # -- internal ---------------------------------------------------------
    def _next(self):
        if self._cancelled:
            self.finished.emit(False, self.tr('Cancelled'))
            return
        if self._i >= len(self.frames):
            self.finished.emit(True, self.tr('{} frames written').format(len(self.frames)))
            return

        extent = self.frames[self._i]
        if extent == self._raw_extent and self._raw_image is not None:
            # Same map view: reuse the map image, no new tile requests
            self._finish_frame()
            return
        if self.stable:
            self._next_stable()
            return

        self.ms.setExtent(QgsRectangle(*extent))
        self._job = QgsMapRendererParallelJob(self.ms)
        self._job.finished.connect(self._on_job_finished)
        self._job.start()

    def _on_job_finished(self):
        job, self._job = self._job, None
        if self._cancelled or job is None:
            self.finished.emit(False, self.tr('Cancelled'))
            return
        if self._pending is not None:                    # master image (stable mode)
            g, ext, upp = self._pending
            self._pending = None
            img = job.renderedImage()
            # half-resolution copy (area-averaged) for frames shrunk by more than
            # ~1.4×: bilinear scaling alone would alias fine lines and text
            half = img.scaled(max(1, img.width() // 2), max(1, img.height() // 2),
                              KEEP_ASPECT_IGNORE, SMOOTH_SCALE)
            self._masters[g] = (img, half, ext, upp)
            self._next_stable()
            return
        self._raw_extent = self.frames[self._i]
        self._raw_image = job.renderedImage()
        self._finish_frame()

    # -- stable mode ------------------------------------------------------
    def _render_master(self, g):
        """One image for all frames of group g: the union of their extents at
        the resolution of the most zoomed-in frame. The DPI is chosen so that
        symbols and labels have their normal size in the middle of the
        group's scale range."""
        first, last = self._groups[g]
        ext = self.frames[first:last + 1]
        w_px = float(self.size[0])
        upps = [(e[2] - e[0]) / w_px for e in ext]
        upp = min(upps)
        mid = math.sqrt(min(upps) * max(upps))
        x0, y0 = min(e[0] for e in ext), min(e[1] for e in ext)
        x1, y1 = max(e[2] for e in ext), max(e[3] for e in ext)
        cols = int(math.ceil((x1 - x0) / upp)) + 2               # a pixel of margin
        rows = int(math.ceil((y1 - y0) / upp)) + 2
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        extent = (cx - cols * upp / 2.0, cy - rows * upp / 2.0, cx + cols * upp / 2.0, cy + rows * upp / 2.0)
        self._pending = (g, extent, upp)
        self.ms.setExtent(QgsRectangle(*extent))
        self.ms.setOutputSize(QSize(cols, rows))
        self.ms.setOutputDpi(self._dpi * mid / upp)
        self._job = QgsMapRendererParallelJob(self.ms)
        self._job.finished.connect(self._on_job_finished)
        self._job.start()

    def _next_stable(self):
        i = self._i
        groups = [g for g, (a, b) in enumerate(self._groups) if a <= i <= b]
        for g in list(self._masters):                    # free masters no longer needed
            if g not in groups:
                del self._masters[g]
        for g in groups:
            if g not in self._masters:
                self._render_master(g)
                return
        extent = self.frames[i]
        image = self._cut(self._masters[groups[0]], extent)
        if len(groups) == 2:                             # overlap: cross-fade into the next master
            first_b = self._groups[groups[1]][0]
            last_a = self._groups[groups[0]][1]
            alpha = (i - first_b + 1) / float(last_a - first_b + 2)
            p = QPainter(image)
            p.setOpacity(alpha)
            p.drawImage(0, 0, self._cut(self._masters[groups[1]], extent))
            p.end()
        self._raw_extent = extent
        self._raw_image = image
        self._finish_frame()

    def _cut(self, master, extent):
        """Frame image cut out of a master with sub-pixel accuracy."""
        img, half, ext, upp = master
        if (extent[2] - extent[0]) / float(self.size[0]) > upp * 1.41:
            img = half
        ux = (ext[2] - ext[0]) / img.width()            # map units per master pixel
        uy = (ext[3] - ext[1]) / img.height()
        src = QRectF((extent[0] - ext[0]) / ux, (ext[3] - extent[3]) / uy,
                     (extent[2] - extent[0]) / ux, (extent[3] - extent[1]) / uy)
        out = QImage(self.size[0], self.size[1], IMG_ARGB32)
        out.fill(self.ms.backgroundColor())
        p = QPainter(out)
        p.setRenderHint(SMOOTH_PIXMAP, True)
        p.drawImage(QRectF(0, 0, self.size[0], self.size[1]), img, src)
        p.end()
        return out

    def _finish_frame(self):
        image = self._raw_image.copy()
        overlay = self.overlays[self._i] if self.overlays else None
        if overlay or self.style.get('ghost'):
            self._draw_overlay(image, self.frames[self._i], overlay or {})
        path = self.frame_path(self._i)
        if not image.save(path, 'PNG'):
            self.finished.emit(False, self.tr('Could not write {}').format(path))
            return
        self._i += 1
        self.progress.emit(self._i, len(self.frames))
        # via the event loop: no deep recursion, GUI stays responsive
        QTimer.singleShot(0, self._next)

    def _draw_overlay(self, image, extent, overlay):
        xmin, ymin, xmax, ymax = extent
        sx = image.width() / (xmax - xmin)
        sy = image.height() / (ymax - ymin)

        def px(c):
            return QPointF((c[0] - xmin) * sx, (ymax - c[1]) * sy)

        def path_of(coords):
            path = QPainterPath(px(coords[0]))
            for c in coords[1:]:
                path.lineTo(px(c))
            return path

        p = QPainter(image)
        p.setRenderHint(ANTIALIAS, True)
        p.setBrush(NO_BRUSH)
        color = QColor(self.style.get('line_color', QColor('#e31a1c')))
        width = float(self.style.get('line_width', 6))

        ghost = self.style.get('ghost')
        if ghost and len(ghost) > 1:
            faint = QColor(color)
            faint.setAlphaF(0.3)
            p.setPen(self._pen(faint, width * 0.6))
            p.drawPath(path_of(ghost))

        line = overlay.get('line')
        if line and len(line) > 1:
            path = path_of(line)
            p.setPen(self._pen(QColor(255, 255, 255, 200), width + 4))   # halo
            p.drawPath(path)
            p.setPen(self._pen(color, width))
            p.drawPath(path)

        point = overlay.get('point')
        size = self.style.get('marker_size', 0)
        if point and size:
            r = size / 2.0
            pen = QPen(QColor('white'))
            pen.setWidthF(max(2.0, r / 4.0))
            p.setPen(pen)
            p.setBrush(QColor(self.style.get('marker_color', color)))
            p.drawEllipse(px(point), r, r)
        p.end()

    @staticmethod
    def _pen(color, width):
        pen = QPen(color)
        pen.setWidthF(width)
        pen.setCapStyle(ROUND_CAP)
        pen.setJoinStyle(ROUND_JOIN)
        return pen
