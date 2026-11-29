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
"""

import os

from qgis.core import QgsMapRendererParallelJob, QgsMapSettings, QgsRectangle
from qgis.PyQt.QtCore import QObject, QPointF, QSize, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QPainter, QPainterPath, QPen

from .compat import ANTIALIAS, NO_BRUSH, ROUND_CAP, ROUND_JOIN


class FrameRenderer(QObject):
    progress = pyqtSignal(int, int)      # done, total
    finished = pyqtSignal(bool, str)     # ok, message

    def __init__(self, layers, crs, size, frames, out_dir, background=None,
                 overlays=None, style=None, parent=None):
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

        self.ms = QgsMapSettings()
        self.ms.setLayers(layers)
        self.ms.setDestinationCrs(crs)
        self.ms.setOutputSize(QSize(size[0], size[1]))
        self.ms.setBackgroundColor(background or QColor('white'))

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

        self.ms.setExtent(QgsRectangle(*extent))
        self._job = QgsMapRendererParallelJob(self.ms)
        self._job.finished.connect(self._on_job_finished)
        self._job.start()

    def _on_job_finished(self):
        job, self._job = self._job, None
        if self._cancelled or job is None:
            self.finished.emit(False, self.tr('Cancelled'))
            return
        self._raw_extent = self.frames[self._i]
        self._raw_image = job.renderedImage()
        self._finish_frame()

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
