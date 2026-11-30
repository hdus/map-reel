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

QGIS side of the 3D flight: export terrain, map texture, route and scene
settings for blender_flight.py.

All exported coordinates are local metres (x east, y north) in the UTM zone
of the route, shifted so the route centre is the origin. Blender works in
true metres regardless of the project CRS (EPSG:3857, 2056, ...).
"""

import json
import math
import os
import shutil

import numpy as np

from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsMapSettings, QgsPointXY, QgsProject, QgsRectangle)
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor

from .utm import utm_to_lonlat

HERE = os.path.dirname(__file__)
BLENDER_SCRIPT = 'blender_flight.py'
MAX_DEM_CELLS = 1500          # per side; keeps the Blender mesh manageable
DETAIL_TILE_PX = 2048         # nominal pixels per detail tile side
# Blender is restarted after this many frames, so memory that accumulates in
# long renders cannot slow the rendering down
FRAMES_PER_BLENDER_RUN = 100


class ExportError(Exception):
    pass


class LocalFrame:
    """Metric working frame: the UTM zone of the route, shifted so that the
    route centre is the origin (keeps Blender's float32 coordinates small).

    A standard EPSG CRS is used on purpose: a custom PROJ string (e.g. aeqd)
    can silently fail to transform in one direction in some QGIS builds.
    """

    def __init__(self, route_coords, route_crs):
        project = QgsProject.instance()
        xs = [c[0] for c in route_coords]
        ys = [c[1] for c in route_coords]
        centre = QgsPointXY((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
        wgs = QgsCoordinateReferenceSystem('EPSG:4326')
        ll = QgsCoordinateTransform(route_crs, wgs, project).transform(centre)
        zone = min(60, max(1, int((ll.x() + 180) // 6) + 1))
        epsg = (32600 if ll.y() >= 0 else 32700) + zone
        self.zone, self.north = zone, ll.y() >= 0
        self.crs = QgsCoordinateReferenceSystem('EPSG:{}'.format(epsg))
        if not self.crs.isValid():
            raise ExportError('Could not create CRS EPSG:{}'.format(epsg))
        c = QgsCoordinateTransform(route_crs, self.crs, project).transform(centre)
        self.origin = (round(c.x(), -2), round(c.y(), -2))

    def to_local(self, coords, src_crs):
        tr = QgsCoordinateTransform(src_crs, self.crs, QgsProject.instance())
        ox, oy = self.origin
        out = []
        for x, y in coords:
            p = tr.transform(QgsPointXY(x, y))
            out.append((p.x() - ox, p.y() - oy))
        return out

    def rect(self, bounds):
        """Local bounds -> QgsRectangle in self.crs."""
        ox, oy = self.origin
        xmin, ymin, xmax, ymax = bounds
        return QgsRectangle(xmin + ox, ymin + oy, xmax + ox, ymax + oy)


def scene_bounds(local_route, margin_m):
    xs = [c[0] for c in local_route]
    ys = [c[1] for c in local_route]
    return (min(xs) - margin_m, min(ys) - margin_m,
            max(xs) + margin_m, max(ys) + margin_m)


DTYPES = {'Byte': np.uint8, 'Int8': np.int8, 'UInt16': np.uint16, 'Int16': np.int16,
          'UInt32': np.uint32, 'Int32': np.int32, 'Float32': np.float32, 'Float64': np.float64}


def _block_array(block, width, height):
    """QgsRasterBlock -> float32 numpy array with NaN for no data."""
    dt = block.dataType()
    name = getattr(dt, 'name', str(dt)).split('.')[-1]
    if name not in DTYPES:
        raise ExportError('Unsupported DEM data type: {}'.format(name))
    arr = np.frombuffer(bytes(block.data()), dtype=DTYPES[name])
    if arr.size != width * height:
        raise ExportError('The DEM block has an unexpected size.')
    arr = arr.reshape(height, width).astype(np.float32)
    if block.hasNoDataValue():
        arr[arr == np.float32(block.noDataValue())] = np.nan
    return arr


def _bilinear(src, fx, fy):
    """Sample src (rows, cols) at fractional pixel positions; NaN outside."""
    rows, cols = src.shape
    inside = (fx >= 0) & (fy >= 0) & (fx <= cols - 1) & (fy <= rows - 1)
    fx = np.clip(fx, 0, cols - 1.000001)
    fy = np.clip(fy, 0, rows - 1.000001)
    ix, iy = np.floor(fx).astype(np.int64), np.floor(fy).astype(np.int64)
    tx, ty = (fx - ix).astype(np.float32), (fy - iy).astype(np.float32)
    out = (src[iy, ix] * (1 - tx) * (1 - ty) + src[iy, ix + 1] * tx * (1 - ty)
           + src[iy + 1, ix] * (1 - tx) * ty + src[iy + 1, ix + 1] * tx * ty)
    out[~inside] = np.nan
    return out


def _write_debug(out_file, lines):
    try:
        with open(os.path.join(os.path.dirname(out_file), 'dem_debug.txt'), 'w', encoding='utf-8') as fh:
            fh.write('\n'.join(lines) + '\n')
    except OSError:
        pass


def _fail(out_file, lines, message):
    _write_debug(out_file, lines)
    raise ExportError(message + '\n\n' + '\n'.join(lines))


def dem_crs_of(dem_layer):
    """A self-contained, valid copy of the DEM layer's CRS.

    The provider's crs() can come back to Python as an object QGIS treats as
    invalid in a transform (coordinates then pass through unchanged), so the
    layer CRS is used and rebuilt from its authority id when possible.
    """
    crs = QgsCoordinateReferenceSystem(dem_layer.crs())
    if crs.authid():
        by_id = QgsCoordinateReferenceSystem(crs.authid())
        if by_id.isValid():
            return by_id
    if not crs.isValid():
        raise ExportError('The elevation model "{}" has no valid CRS.'.format(dem_layer.name()))
    return crs


WGS84_IDS = ('EPSG:4326', 'OGC:CRS84')


def _qgis_positions(frame, dem_crs, cxs, cys, coarse_step, debug, out_file):
    """Cell centres -> DEM CRS with QgsCoordinateTransform on a coarse grid,
    interpolated in between. Several ways of building the transform are
    tried; the first one that is valid and actually moves coordinates wins."""
    nx, ny = len(cxs), len(cys)
    ox, oy = frame.origin
    project = QgsProject.instance()
    src_ids = [frame.crs, QgsCoordinateReferenceSystem(frame.crs.authid())]
    dst_ids = [dem_crs, QgsCoordinateReferenceSystem(dem_crs.authid())]
    probe = QgsPointXY(float(cxs[0]) + ox, float(cys[0]) + oy)
    tr = None
    for k, (src, dst, ctx) in enumerate((s_, d_, c_) for s_ in src_ids for d_ in dst_ids
                                        for c_ in (project, project.transformContext())):
        cand = QgsCoordinateTransform(src, dst, ctx)
        p = cand.transform(probe) if cand.isValid() else probe
        moved = abs(p.x() - probe.x()) > 1e-6 or abs(p.y() - probe.y()) > 1e-6
        debug.append('transform variant {}: valid {}, moves coordinates {}'.format(k, cand.isValid(), moved))
        if cand.isValid() and moved:
            tr = cand
            break
    if tr is None:
        _fail(out_file, debug, 'QGIS cannot transform from {} to the CRS of the elevation model ({}). '
              'Reproject the elevation model to EPSG:4326 (e.g. with "Warp (reproject)") and try '
              'again.'.format(frame.crs.authid(), dem_crs.authid()))

    ix = np.unique(np.append(np.arange(0, nx, coarse_step), nx - 1))
    iy = np.unique(np.append(np.arange(0, ny, coarse_step), ny - 1))
    sx = np.empty((len(iy), len(ix)))
    sy = np.empty((len(iy), len(ix)))
    for r, j in enumerate(iy):
        for c, i in enumerate(ix):
            p = tr.transform(QgsPointXY(float(cxs[i]) + ox, float(cys[j]) + oy))
            sx[r, c], sy[r, c] = p.x(), p.y()
    out = []
    for coarse in (sx, sy):
        rows = np.array([np.interp(np.arange(nx), ix, coarse[r]) for r in range(len(iy))])
        out.append(np.array([np.interp(np.arange(ny), iy, rows[:, c]) for c in range(nx)]).T)
    return out[0], out[1]


def export_dem(dem_layer, frame, bounds, out_file, max_cells=MAX_DEM_CELLS, min_res=25.0,
               coarse_step=16, max_src_px=8000):
    """Resample the DEM onto a regular grid in the local CRS.

    Reads one block from the DEM provider in its own CRS and resamples it
    with numpy (bilinear). Only a coarse grid of points goes through
    QgsCoordinateTransform; the source positions in between are
    interpolated, which is exact enough for any smooth projection.
    Returns the bounds of the cell CENTRES (= mesh vertices), the bounds of
    the cell EDGES and the grid shape.
    """
    prov = dem_layer.dataProvider()
    if prov is None or not dem_layer.isValid():
        raise ExportError('The elevation model layer is not valid.')
    if prov.bandCount() != 1:
        raise ExportError('"{}" has {} bands – please choose a single-band elevation model '
                          '(e.g. SRTM), not a map layer.'.format(dem_layer.name(), prov.bandCount()))

    dem_crs = dem_crs_of(dem_layer)
    debug = ['layer: {} | provider: {} | crs: {}'.format(
        dem_layer.name(), dem_layer.providerType(), dem_crs.authid() or dem_crs.toProj()),
        'working crs: {} origin {:.0f} {:.0f}'.format(frame.crs.authid(), *frame.origin)]
    xmin, ymin, xmax, ymax = bounds
    res = max(min_res, (xmax - xmin) / max_cells, (ymax - ymin) / max_cells)
    nx = max(2, int(math.ceil((xmax - xmin) / res)))
    ny = max(2, int(math.ceil((ymax - ymin) / res)))
    xmax, ymin = xmin + nx * res, ymax - ny * res     # whole cells
    cxs = xmin + res / 2 + np.arange(nx) * res        # cell centres, west -> east
    cys = ymax - res / 2 - np.arange(ny) * res        # north -> south

    ox, oy = frame.origin
    if dem_crs.authid() in WGS84_IDS:
        # Most common case (SRTM): exact inverse UTM in numpy, no PROJ involved
        gx, gy = np.meshgrid(cxs + ox, cys + oy)
        src_x, src_y = utm_to_lonlat(gx, gy, frame.zone, frame.north)
        debug.append('positions: numpy inverse UTM zone {}{}'.format(frame.zone, 'N' if frame.north else 'S'))
    else:
        src_x, src_y = _qgis_positions(frame, dem_crs, cxs, cys, coarse_step, debug, out_file)

    # source window, aligned to the DEM's pixel grid
    ext = prov.extent()
    pw = ext.width() / prov.xSize()
    ph = ext.height() / prov.ySize()
    c0 = max(0, int(math.floor((src_x.min() - ext.xMinimum()) / pw)) - 2)
    c1 = min(prov.xSize(), int(math.ceil((src_x.max() - ext.xMinimum()) / pw)) + 2)
    r0 = max(0, int(math.floor((ext.yMaximum() - src_y.max()) / ph)) - 2)
    r1 = min(prov.ySize(), int(math.ceil((ext.yMaximum() - src_y.min()) / ph)) + 2)
    if c1 - c0 < 2 or r1 - r0 < 2:
        raise ExportError('The DEM does not cover the area of the route.')
    win = QgsRectangle(ext.xMinimum() + c0 * pw, ext.yMaximum() - r1 * ph,
                       ext.xMinimum() + c1 * pw, ext.yMaximum() - r0 * ph)
    w, h = c1 - c0, r1 - r0
    scale = max(1.0, max(w, h) / float(max_src_px))  # very large areas: read coarser
    bw, bh = max(2, int(w / scale)), max(2, int(h / scale))

    debug.append('local grid: {}x{} cells, {:.1f} m'.format(nx, ny, res))
    debug.append('route area in DEM crs: x {:.6f} .. {:.6f}, y {:.6f} .. {:.6f}'.format(
        src_x.min(), src_x.max(), src_y.min(), src_y.max()))
    debug.append('DEM extent: {:.6f} {:.6f} {:.6f} {:.6f}, size {}x{}'.format(
        ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum(), prov.xSize(), prov.ySize()))
    debug.append('window cols {}..{} rows {}..{}, block {}x{}'.format(c0, c1, r0, r1, bw, bh))

    block = prov.block(1, win, bw, bh)
    if block is None or not block.isValid():
        _fail(out_file, debug, 'Could not read the elevation model in the area of the route.')
    src = _block_array(block, bw, bh)
    raw_valid = int(np.isfinite(src).sum())
    if prov.sourceHasNoDataValue(1):
        src[src == np.float32(prov.sourceNoDataValue(1))] = np.nan
    finite = src[np.isfinite(src)]
    debug.append('block type {}, nodata {} / source nodata {}, valid {} -> {} of {}, range {}'.format(
        getattr(block.dataType(), 'name', block.dataType()),
        block.noDataValue() if block.hasNoDataValue() else '-',
        prov.sourceNoDataValue(1) if prov.sourceHasNoDataValue(1) else '-',
        raw_valid, finite.size, src.size,
        '{:.1f}..{:.1f}'.format(finite.min(), finite.max()) if finite.size else '-'))

    # fractional pixel positions inside the block (pixel centres at .5)
    fx = (src_x - win.xMinimum()) / (win.width() / bw) - 0.5
    fy = (win.yMaximum() - src_y) / (win.height() / bh) - 0.5
    arr = _bilinear(src, fx, fy).astype(np.float32)
    debug.append('sample positions px x {:.1f}..{:.1f} y {:.1f}..{:.1f}, valid cells {} of {}'.format(
        fx.min(), fx.max(), fy.min(), fy.max(), int(np.isfinite(arr).sum()), arr.size))

    if np.isnan(arr).all():
        _fail(out_file, debug, 'The DEM has no data in the area of the route.')
    _write_debug(out_file, debug)
    np.save(out_file, arr)
    centres = (xmin + res / 2, ymin + res / 2, xmax - res / 2, ymax - res / 2)
    return centres, (xmin, ymin, xmax, ymax), arr.shape


def detail_tiles(local_route, vertex_bounds, shape, tile_cells, corridor_m):
    """Tiles of the DEM grid (tile_cells quads per side) that lie within
    corridor_m of the route. Returns [(tx, ty), ...] and, per tile, the
    vertex bounds (xmin, ymin, xmax, ymax). Rows count from the north."""
    xmin, ymin, xmax, ymax = vertex_bounds
    ny, nx = shape
    res = (xmax - xmin) / (nx - 1)
    ntx = int(math.ceil((nx - 1) / tile_cells))
    nty = int(math.ceil((ny - 1) / tile_cells))
    tile_m = tile_cells * res
    pts = np.asarray(local_route, dtype=np.float64)
    seg = np.hypot(*np.diff(pts, axis=0).T)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    step = max(res, min(corridor_m, tile_m) / 4)
    d = np.linspace(0, cum[-1], max(2, int(cum[-1] / step) + 1))
    px, py = np.interp(d, cum, pts[:, 0]), np.interp(d, cum, pts[:, 1])
    marked = set()
    for x, y in zip(px, py):
        c0 = int(np.clip(math.floor((x - corridor_m - xmin) / tile_m), 0, ntx - 1))
        c1 = int(np.clip(math.floor((x + corridor_m - xmin) / tile_m), 0, ntx - 1))
        r0 = int(np.clip(math.floor((ymax - (y + corridor_m)) / tile_m), 0, nty - 1))
        r1 = int(np.clip(math.floor((ymax - (y - corridor_m)) / tile_m), 0, nty - 1))
        for tx in range(c0, c1 + 1):
            for ty in range(r0, r1 + 1):
                marked.add((tx, ty))
    out = []
    for tx, ty in sorted(marked):
        i0, j0 = tx * tile_cells, ty * tile_cells
        i1, j1 = min(i0 + tile_cells, nx - 1), min(j0 + tile_cells, ny - 1)
        out.append(((tx, ty), (xmin + i0 * res, ymax - j1 * res, xmin + i1 * res, ymax - j0 * res)))
    return out


def texture_settings(layers, frame, edge_bounds, tex_px, background=None):
    """QgsMapSettings for rendering the map texture over the DEM area."""
    xmin, ymin, xmax, ymax = edge_bounds
    w, h = xmax - xmin, ymax - ymin
    if w >= h:
        size = QSize(tex_px, max(1, int(round(tex_px * h / w))))
    else:
        size = QSize(max(1, int(round(tex_px * w / h))), tex_px)
    ms = QgsMapSettings()
    ms.setLayers(layers)
    ms.setDestinationCrs(frame.crs)
    ms.setOutputSize(size)
    ms.setExtent(frame.rect(edge_bounds))
    ms.setBackgroundColor(background or QColor('white'))
    ms.setTransformContext(QgsProject.instance().transformContext())
    return ms


def write_scene(out_dir, vertex_bounds, texture_bounds, local_route, params, tiles=None, intro=None):
    """scene.json + copy of the Blender script. intro: None or
    {'fade_widths': [m, ...], 'rate': 1/s, 'descent_frames': n}. Returns the
    number of frames Blender renders."""
    scene = {
        'dem': {'file': 'dem.npy', 'bounds': list(vertex_bounds),
                'vertical_scale': params['vertical_scale']},
        'texture': {'file': 'texture.png', 'bounds': list(texture_bounds)},
        'route': [list(c) for c in local_route],
        'tiles': tiles,
        'intro': intro,
        'animation': {'fps': params['fps'], 'duration': params['duration'],
                      'hold_start': params['hold_start'], 'hold_end': params['hold_end'],
                      'easing': params['easing']},
        'camera': {'distance': params['cam_distance'], 'height': params['cam_height'],
                   'lookahead': params['lookahead'], 'heading_smooth': params['cam_distance'] * 0.6,
                   'clearance': params['clearance'], 'smooth_seconds': params['smooth'],
                   'lens': params['lens']},
        'style': {'line_color': params['line_color'], 'line_width': params['line_width'],
                  'line_lift': 3.0, 'ghost': params['ghost'], 'marker': params['marker'],
                  'trail': params.get('trail', True),
                  'marker_color': params['marker_color']},
        'light': {'sun_azimuth': 225, 'sun_elevation': 35, 'sun_strength': 3.5, 'sky': '#a9c8e8'},
        'output': {'size': list(params['size']), 'engine': params['engine'],
                   'samples': params['samples'], 'frames_dir': '.'},
    }
    with open(os.path.join(out_dir, 'scene.json'), 'w', encoding='utf-8') as fh:
        json.dump(scene, fh, indent=1)
    shutil.copy(os.path.join(HERE, BLENDER_SCRIPT), os.path.join(out_dir, BLENDER_SCRIPT))
    shutil.copy(os.path.join(HERE, 'rig.py'), os.path.join(out_dir, 'rig.py'))
    fps = params['fps']
    # same frame count as blender_flight.py computes it
    pre = len(intro['fade_widths']) if intro else 0   # the descent overlaps the flight
    return pre + (int(round(params['hold_start'] * fps)) + max(2, int(round(params['duration'] * fps)))
                  + int(round(params['hold_end'] * fps)))


def intro_width(start, vertex_bounds, aspect, limit):
    """Ground width (m) of the straight-down view above the route start
    that still lies completely on the terrain: the 2D zoom ends with this
    width and Blender starts with it. aspect = image height / width."""
    x0, y0 = start
    xmin, ymin, xmax, ymax = vertex_bounds
    half_w = max(0.0, min(x0 - xmin, xmax - x0))
    half_h = max(0.0, min(y0 - ymin, ymax - y0))
    width = 0.85 * min(2.0 * half_w, 2.0 * half_h / aspect)
    return max(200.0, min(width, limit))


def blender_args(out_dir, first=None, last=None):
    args = ['-b', '--factory-startup', '--python-exit-code', '1',
            '-P', os.path.join(out_dir, BLENDER_SCRIPT),
            '--', os.path.join(out_dir, 'scene.json')]
    if first is not None and last is not None:
        args += ['--frames', '{}:{}'.format(first, last)]      # 1-based, inclusive
    return args


def frame_chunks(total, size=FRAMES_PER_BLENDER_RUN):
    """[(first, last), ...] 1-based inclusive ranges of at most size frames."""
    return [(a, min(a + size - 1, total)) for a in range(1, total + 1, size)]
