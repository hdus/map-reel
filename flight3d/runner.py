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

Runs a 3D flight: export (DEM, texture, scene) -> Blender -> frames.

Everything is asynchronous: the texture is rendered with a parallel map
render job, Blender runs as a QProcess; progress is parsed from its output.
"""

import hashlib
import json
import math
import os
import re
import shutil

from qgis.core import QgsMapLayerStyle, QgsMapRendererParallelJob
from qgis.PyQt.QtCore import QObject, QProcess, pyqtSignal
from qgis.PyQt.QtGui import QColor, QImage, QPainter

from ..animation import intro_zoom_widths
from ..compat import IMG_ARGB32, PROC_FAILED_TO_START, PROC_MERGED, PROC_NOT_RUNNING
from ..renderer import FrameRenderer
from . import exporter

INTRO_DIR = 'intro'
EXPORT_CACHE = 'export.json'
EXPORT_VERSION = 1          # raise when the export format changes

FRAME_RE = re.compile(r'\[map-reel\] frame (\d+)/(\d+)')


class FlightRunner(QObject):
    progress = pyqtSignal(int, int)      # done, total
    status = pyqtSignal(str)
    finished = pyqtSignal(bool, str)     # ok, message

    def __init__(self, blender, out_dir, route, route_crs, dem_layer, tex_layers,
                 params, background=None, parent=None):
        super().__init__(parent)
        self.blender = blender
        self.out_dir = out_dir
        self.route = route
        self.route_crs = route_crs
        self.dem_layer = dem_layer
        self.tex_layers = tex_layers
        self.params = params
        self.background = background
        self._job = None
        self._proc = None
        self._log = []
        self._logfile = None
        self._chunks = []
        self._chunk_index = 0
        self._chunk_done = False
        self._total = 0
        self._cancelled = False
        self._vertex_bounds = None
        self._edge_bounds = None
        self._local_route = None
        self._frame = None
        self._shape = None
        self._tiles = []          # [((tx, ty), bounds), ...] still to render
        self._tile_done = []      # [{'tx', 'ty', 'file'}, ...]
        self._tile_cells = 0
        self._tile_total = 0
        self._intro = None        # {'fade_widths', 'rate', 'descent_frames'} for Blender
        self._intro_frames = 0    # frames of the 2D zoom
        self._renderer = None

    # -- public -----------------------------------------------------------
    def start(self):
        try:
            frame = exporter.LocalFrame(self.route, self.route_crs)
            self._frame = frame
            self._local_route = frame.to_local(self.route, self.route_crs)
            if self._load_export():
                self.status.emit(self.tr('Terrain and map unchanged – reusing the export'))
                self._after_export()
                return
            self.status.emit(self.tr('Exporting terrain …'))
            try:                       # an interrupted export must never look reusable
                os.remove(os.path.join(self.out_dir, EXPORT_CACHE))
            except OSError:
                pass
            bounds = exporter.scene_bounds(self._local_route, self.params['margin'])
            self._vertex_bounds, self._edge_bounds, shape = exporter.export_dem(
                self.dem_layer, frame, bounds, os.path.join(self.out_dir, 'dem.npy'))
        except exporter.ExportError as exc:
            self.finished.emit(False, str(exc))
            return
        except Exception as exc:                      # noqa: BLE001 – GDAL/IO errors
            self.finished.emit(False, self.tr('Export failed: {}').format(exc))
            return

        self._shape = shape
        self.status.emit(self.tr('Rendering map texture ({}×{} terrain cells) …').format(
            shape[1], shape[0]))
        ms = exporter.texture_settings(self.tex_layers, self._frame, self._edge_bounds,
                                       self.params['texture_px'], self.background)
        self._job = QgsMapRendererParallelJob(ms)
        self._job.finished.connect(self._on_texture)
        self._job.start()

    def cancel(self):
        self._cancelled = True
        if self._job is not None:
            self._job.cancelWithoutBlocking()
        if self._renderer is not None:
            self._renderer.cancel()
        if self._proc is not None and self._proc.state() != PROC_NOT_RUNNING:
            self._proc.kill()

    # -- internal ---------------------------------------------------------
    def _on_texture(self):
        job, self._job = self._job, None
        if self._cancelled or job is None:
            return
        path = os.path.join(self.out_dir, 'texture.png')
        if not job.renderedImage().save(path, 'PNG'):
            self.finished.emit(False, self.tr('Could not write {}').format(path))
            return
        self._plan_tiles()
        self._next_tile()

    # -- detail tiles along the route -------------------------------------
    def _plan_tiles(self):
        res_px = float(self.params.get('detail_res', 0) or 0)       # metres per pixel, 0 = off
        if res_px <= 0:
            return
        xmin, _ymin, xmax, _ymax = self._vertex_bounds
        cell = (xmax - xmin) / (self._shape[1] - 1)
        tile_m = exporter.DETAIL_TILE_PX * res_px
        self._tile_cells = max(4, int(round(tile_m / cell)))
        self._tiles = exporter.detail_tiles(self._local_route, self._vertex_bounds, self._shape,
                                            self._tile_cells, self.params['corridor'])
        self._tile_total = len(self._tiles)
        os.makedirs(os.path.join(self.out_dir, 'tiles'), exist_ok=True)

    def _next_tile(self):
        if self._cancelled:
            return
        if not self._tiles:
            self._save_export()
            self._after_export()
            return
        (tx, ty), bounds = self._tiles[0]
        done = self._tile_total - len(self._tiles)
        self.status.emit(self.tr('Rendering detail texture {}/{} …').format(done + 1, self._tile_total))
        self.progress.emit(done, self._tile_total)
        width_m = bounds[2] - bounds[0]
        px = min(exporter.DETAIL_TILE_PX * 2, max(64, int(math.ceil(width_m / self.params['detail_res']))))
        ms = exporter.texture_settings(self.tex_layers, self._frame, bounds, px, self.background)
        self._job = QgsMapRendererParallelJob(ms)
        self._job.finished.connect(self._on_tile)
        self._job.start()

    def _on_tile(self):
        job, self._job = self._job, None
        if self._cancelled or job is None:
            return
        (tx, ty), _bounds = self._tiles.pop(0)
        rel = os.path.join('tiles', 'tex_{}_{}.jpg'.format(tx, ty))
        if not job.renderedImage().save(os.path.join(self.out_dir, rel), 'JPG', 92):
            self.finished.emit(False, self.tr('Could not write {}').format(rel))
            return
        self._tile_done.append({'tx': tx, 'ty': ty, 'file': rel})
        self._next_tile()

    def _after_export(self):
        if self.params.get('intro'):
            self._start_intro()
        else:
            self._start_blender()

    # -- export cache: skip terrain and map export when nothing changed ----
    def _export_key(self):
        """Fingerprint of everything that goes into dem.npy, texture.png and
        the detail tiles: route, terrain, map layers with their styles and
        the export settings. Camera, timing and render settings are not part
        of it – changing them re-renders without exporting again."""
        def style(layer):
            try:
                st = QgsMapLayerStyle()
                st.readFromLayer(layer)
                return hashlib.sha256(st.xmlData().encode('utf-8')).hexdigest()
            except Exception:                        # noqa: BLE001 – no style: never reuse
                return os.urandom(8).hex()

        p = self.params
        data = {
            'v': EXPORT_VERSION,
            'crs': self._frame.crs.authid(), 'origin': list(self._frame.origin),
            'route': [[round(x, 1), round(y, 1)] for x, y in self._local_route],
            'dem': [self.dem_layer.id(), self.dem_layer.source(), style(self.dem_layer)],
            'layers': [[lyr.id(), lyr.source(), style(lyr)] for lyr in self.tex_layers],
            'background': self.background.name() if self.background is not None else '',
            'margin': p['margin'], 'texture_px': p['texture_px'],
            'detail_res': p.get('detail_res') or 0, 'corridor': p['corridor'],
        }
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode('utf-8')).hexdigest()

    def _load_export(self):
        if not self.params.get('reuse_export', True):
            return False
        path = os.path.join(self.out_dir, EXPORT_CACHE)
        try:
            with open(path, encoding='utf-8') as fh:
                cache = json.load(fh)
            if cache.get('key') != self._export_key():
                return False
            files = ['dem.npy', 'texture.png'] + [t['file'] for t in cache['tiles']]
            if not all(os.path.isfile(os.path.join(self.out_dir, f)) for f in files):
                return False
            self._vertex_bounds = tuple(cache['vertex_bounds'])
            self._edge_bounds = tuple(cache['edge_bounds'])
            self._shape = tuple(cache['shape'])
            self._tile_cells = cache['tile_cells']
            self._tile_done = cache['tiles']
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _save_export(self):
        cache = {'key': self._export_key(), 'vertex_bounds': list(self._vertex_bounds),
                 'edge_bounds': list(self._edge_bounds), 'shape': list(self._shape),
                 'tile_cells': self._tile_cells, 'tiles': self._tile_done}
        try:
            with open(os.path.join(self.out_dir, EXPORT_CACHE), 'w', encoding='utf-8') as fh:
                json.dump(cache, fh)
        except OSError:
            pass                                     # only a cache

    # -- intro: 2D zoom from far away onto the start of the route ---------
    def _start_intro(self):
        p = self.params
        fps = p['fps']
        width_px, height_px = p['size']
        aspect = height_px / float(width_px)
        far = float(p['intro_width'])
        handover = exporter.intro_width(self._local_route[0], self._vertex_bounds, aspect, 0.5 * far)
        ox, oy = self._frame.origin
        sx, sy = self._local_route[0][0] + ox, self._local_route[0][1] + oy
        fade = max(2, int(round(p.get('intro_fade', 0.8) * fps)))
        # The zoom works in the UTM frame of the terrain, so its pictures match
        # Blender's straight-down view (north up, same ground width). It never
        # brakes: during the cross-fade both keep zooming at the same rate.
        widths, rate = intro_zoom_widths(far, handover, fps, p['intro_seconds'],
                                         p.get('intro_hold', 1.0), fade)
        extents = [(sx - w / 2.0, sy - w * aspect / 2.0, sx + w / 2.0, sy + w * aspect / 2.0)
                   for w in widths]
        self._intro_frames = len(extents)
        self._intro = {'fade_widths': widths[-fade:], 'rate': rate,
                       'descent_frames': max(1, int(round(p['descent_seconds'] * fps)))}
        style = {'line_color': QColor(p['line_color']), 'line_width': p.get('line_px', 6),
                 'marker_color': QColor(p['marker_color']),
                 'marker_size': p.get('marker_px', 28) if p['marker'] else 0}
        if p['ghost']:
            style['ghost'] = [(x + ox, y + oy) for x, y in self._local_route]
        overlays = [{'point': (sx, sy)}] * len(extents) if p['marker'] else None
        intro_dir = os.path.join(self.out_dir, INTRO_DIR)
        shutil.rmtree(intro_dir, ignore_errors=True)
        os.makedirs(intro_dir)
        self.status.emit(self.tr('Rendering the zoom to the start ({} frames) …').format(len(extents)))
        self._renderer = FrameRenderer(layers=self.tex_layers, crs=self._frame.crs,
                                       size=(width_px, height_px), frames=extents, out_dir=intro_dir,
                                       background=self.background, overlays=overlays, style=style,
                                       parent=self, stable=p.get('stable', True))
        self._renderer.progress.connect(self.progress)
        self._renderer.finished.connect(self._on_intro)
        self._renderer.start()

    def _on_intro(self, ok, msg):
        self._renderer = None
        if self._cancelled:
            return
        if not ok:
            self.finished.emit(False, msg)
            return
        self._start_blender()

    def _compose_intro(self):
        """Put the 2D zoom in front of the Blender frames and cross-fade the
        last zoom frames into the first (still) Blender frames. Result: one
        sequence frame_0000.png … in the output folder."""
        fade = len(self._intro['fade_widths'])
        offset = self._intro_frames - fade
        intro_dir = os.path.join(self.out_dir, INTRO_DIR)

        def out(i):
            return os.path.join(self.out_dir, 'frame_{:04d}.png'.format(i))

        def zoom(i):
            return os.path.join(intro_dir, 'frame_{:04d}.png'.format(i))

        if offset > 0:                                   # make room: shift Blender frames
            for j in range(self._total - 1, -1, -1):
                os.replace(out(j), out(j + offset))
        for i in range(offset):
            os.replace(zoom(i), out(i))
        for j in range(fade):
            base = QImage(zoom(offset + j)).convertToFormat(IMG_ARGB32)
            top = QImage(out(offset + j))
            p = QPainter(base)
            p.setOpacity((j + 1) / float(fade + 1))
            p.drawImage(0, 0, top)
            p.end()
            if not base.save(out(offset + j), 'PNG'):
                raise OSError('could not write ' + out(offset + j))
        shutil.rmtree(intro_dir, ignore_errors=True)
        return offset + self._total

    # -- Blender ----------------------------------------------------------
    def _start_blender(self):
        tiles = None
        if self._tile_done:
            tiles = {'cells': self._tile_cells, 'detail': self._tile_done}
        self._total = exporter.write_scene(self.out_dir, self._vertex_bounds, self._edge_bounds,
                                           self._local_route, self.params, tiles, self._intro)
        # Blender renders in chunks, each in a fresh process: whatever a long
        # render accumulates (memory, GPU state) is released regularly.
        self._chunks = exporter.frame_chunks(self._total)
        self._chunk_index = 0
        try:
            self._logfile = open(os.path.join(self.out_dir, 'blender.log'), 'w', encoding='utf-8')
        except OSError:
            self._logfile = None
        self.progress.emit(0, self._total)
        self._run_chunk()

    def _run_chunk(self):
        first, last = self._chunks[self._chunk_index]
        msg = self.tr('Blender is rendering frames {}–{} of {} …')
        self.status.emit(msg.format(first, last, self._total))
        self._chunk_done = False
        self._proc = QProcess(self)
        self._proc.setProcessChannelMode(PROC_MERGED)
        self._proc.setWorkingDirectory(self.out_dir)
        self._proc.readyReadStandardOutput.connect(self._on_output)
        self._proc.finished.connect(self._on_blender_finished)
        self._proc.errorOccurred.connect(self._on_blender_error)
        self._proc.start(self.blender, exporter.blender_args(self.out_dir, first, last))

    def _on_output(self):
        text = bytes(self._proc.readAllStandardOutput()).decode(errors='replace')
        for line in text.splitlines():
            self._log.append(line)
            if self._logfile is not None:
                self._logfile.write(line + '\n')
            if '[map-reel] done' in line:
                self._chunk_done = True
            m = FRAME_RE.search(line)
            if m:
                self.progress.emit(int(m.group(1)), int(m.group(2)))
        if self._logfile is not None:
            self._logfile.flush()
        del self._log[:-400]

    def _close_log(self):
        if self._logfile is not None:
            self._logfile.close()
            self._logfile = None

    def _on_blender_finished(self, code, _status):
        if self._cancelled:
            self._close_log()
            return
        if code == 0 and self._chunk_done:
            self._chunk_index += 1
            if self._chunk_index < len(self._chunks):
                self._run_chunk()
                return
            self._close_log()
            total = self._total
            if self._intro:
                try:
                    total = self._compose_intro()
                except OSError as exc:
                    self.finished.emit(False, self.tr('Could not join the zoom and the flight: {}')
                                       .format(exc))
                    return
            self.finished.emit(True, self.tr('{} frames written').format(total))
        else:
            self._close_log()
            tail = '\n'.join(self._log[-15:])
            self.finished.emit(False, self.tr('Blender failed (see blender.log):') + '\n' + tail)

    def _on_blender_error(self, error):
        if error == PROC_FAILED_TO_START and not self._cancelled:
            self.finished.emit(False, self.tr('Blender could not be started: {}').format(self.blender))
