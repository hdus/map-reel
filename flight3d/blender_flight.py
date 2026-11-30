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

MapReel – 3D flight renderer for Blender (4.2+ / 5.x).

Run headless:
    blender -b -P blender_flight.py -- scene.json [--frames A:B] [--save-blend]

scene.json is written by the MapReel QGIS plugin. All coordinates are
local metres (x east, y north, z up) with the origin near the route centre.

Builds:  terrain mesh from the DEM grid with the map texture draped on it,
         a route line that grows frame by frame (static tube revealed by a shader), a head
         marker, an optional faint full route, and a chase camera that
         flies behind the head, looks ahead, turns smoothly and keeps a
         clearance above the terrain.
"""

import json
import math
import os
import sys
import time

import bpy
import numpy as np
from mathutils import Matrix

# ------------------------------------------------------------------ args
argv = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
if not argv:
    sys.exit('usage: blender -b -P blender_flight.py -- scene.json [--frames A:B] [--save-blend]')
SCENE_JSON = os.path.abspath(argv[0])
BASE = os.path.dirname(SCENE_JSON)
FRAME_RANGE = None
SAVE_BLEND = '--save-blend' in argv
if '--frames' in argv:
    a, b = argv[argv.index('--frames') + 1].split(':')
    FRAME_RANGE = (int(a), int(b))

with open(SCENE_JSON, encoding='utf-8') as fh:
    S = json.load(fh)
CAM = S['camera']
STY = S['style']
ANI = S['animation']
OUT = S['output']


def log(msg):
    print('[map-reel] ' + msg, flush=True)


# ------------------------------------------------------------------ DEM
dem = np.load(os.path.join(BASE, S['dem']['file'])).astype(np.float32)   # rows: north -> south
xmin, ymin, xmax, ymax = S['dem']['bounds']
ny, nx = dem.shape
vscale = float(S['dem'].get('vertical_scale', 1.0))
dem = np.nan_to_num(dem, nan=float(np.nanmin(dem)) if np.isfinite(dem).any() else 0.0) * vscale
dx = (xmax - xmin) / (nx - 1)
dy = (ymax - ymin) / (ny - 1)


def height(x, y):
    """Bilinear terrain height at local coordinates (arrays allowed)."""
    fx = np.clip((np.asarray(x) - xmin) / dx, 0, nx - 1.0001)
    fy = np.clip((ymax - np.asarray(y)) / dy, 0, ny - 1.0001)
    ix, iy = np.floor(fx).astype(int), np.floor(fy).astype(int)
    tx, ty = fx - ix, fy - iy
    h00 = dem[iy, ix]
    h10 = dem[iy, ix + 1]
    h01 = dem[iy + 1, ix]
    h11 = dem[iy + 1, ix + 1]
    return (h00 * (1 - tx) * (1 - ty) + h10 * tx * (1 - ty)
            + h01 * (1 - tx) * ty + h11 * tx * ty)


# ------------------------------------------------------------------ route
route = np.array(S['route'], dtype=np.float64)          # (n, 2)
seg = np.hypot(*np.diff(route, axis=0).T)
keep = np.concatenate([[True], seg > 1e-6])
route = route[keep]
cum = np.concatenate([[0.0], np.cumsum(np.hypot(*np.diff(route, axis=0).T))])
LENGTH = float(cum[-1])


def along(d):
    """Point(s) at distance d along the route."""
    d = np.clip(np.asarray(d, dtype=np.float64), 0, LENGTH)
    x = np.interp(d, cum, route[:, 0])
    y = np.interp(d, cum, route[:, 1])
    return x, y


# ------------------------------------------------------------------ clean scene
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.unit_settings.system = 'METRIC'
fps = int(ANI['fps'])
n_hold0 = int(round(ANI.get('hold_start', 0) * fps))
n_move = max(2, int(round(ANI['duration'] * fps)))
n_hold1 = int(round(ANI.get('hold_end', 0) * fps))
N = n_hold0 + n_move + n_hold1
# Optional intro: the plugin renders a 2D zoom from far away onto the start
# of the route and cross-fades into this render. The zoom never stops:
# during the cross-fade Blender looks straight down on the start point
# (north up) and shows exactly the ground widths of the overlapping 2D
# frames (`fade_widths`), still zooming in at `rate`. The camera then keeps
# descending at a smoothly decreasing rate while it blends onto the moving
# chase camera at the beginning of the flight and merges with it.
INTRO = S.get('intro') or None
N_FADE = len(INTRO['fade_widths']) if INTRO else 0
N_DESC = min(int(INTRO['descent_frames']), N) if INTRO else 0
N_PRE = N_FADE
NT = N_PRE + N                                      # frames rendered by Blender
scene.frame_start, scene.frame_end = 0, NT - 1     # frame i -> frame_%04d.png
scene.render.fps = fps


def ease(t):
    kind = ANI.get('easing', 'linear')
    if kind == 'smooth':
        return t * t * (3 - 2 * t)
    if kind == 'smoother':
        return t * t * t * (t * (t * 6 - 15) + 10)
    return t


dists = np.array([LENGTH * ease(min(max((i - n_hold0) / (n_move - 1), 0.0), 1.0))
                  for i in range(N)])

# ------------------------------------------------------------------ terrain mesh
# The terrain is one overview mesh (map texture over the whole area) plus,
# optionally, detail tiles along the route, each with its own high-resolution
# texture. Vertex normals come from the global DEM, so there are no shading
# seams where the pieces meet.
t0 = time.time()
xs = np.linspace(xmin, xmax, nx, dtype=np.float32)
ys = np.linspace(ymax, ymin, ny, dtype=np.float32)
GX, GY = np.meshgrid(xs, ys)

# normals from the DEM gradient (rows run north -> south, so d/dy flips sign)
dzdx = np.gradient(dem, dx, axis=1)
dzdy = -np.gradient(dem, dy, axis=0)
NRM = np.dstack([-dzdx, -dzdy, np.ones_like(dem)])
NRM /= np.linalg.norm(NRM, axis=2, keepdims=True)


def image_material(name, path):
    m = bpy.data.materials.new(name)
    if bpy.app.version < (5, 0, 0):
        m.use_nodes = True
    nt = m.node_tree
    bsdf = nt.nodes.get('Principled BSDF')
    tex = nt.nodes.new('ShaderNodeTexImage')
    tex.image = bpy.data.images.load(path)
    tex.interpolation = 'Cubic'
    tex.extension = 'EXTEND'
    nt.links.new(tex.outputs['Color'], bsdf.inputs['Base Color'])
    bsdf.inputs['Roughness'].default_value = 0.95
    for inp in ('Specular IOR Level', 'Specular'):
        if inp in bsdf.inputs:
            bsdf.inputs[inp].default_value = 0.1
    return m


def grid_mesh(name, j0, j1, i0, i1, quad_mask, uv_bounds, material):
    """Mesh over DEM rows j0..j1 / cols i0..i1 (inclusive). quad_mask (or
    None) selects which quads of that block to keep. UVs map uv_bounds
    (xmin, ymin, xmax, ymax) onto 0..1."""
    h, w = j1 - j0 + 1, i1 - i0 + 1
    verts = np.column_stack([GX[j0:j1 + 1, i0:i1 + 1].ravel(), GY[j0:j1 + 1, i0:i1 + 1].ravel(),
                             dem[j0:j1 + 1, i0:i1 + 1].ravel()]).astype(np.float32)
    qy, qx = np.mgrid[0:h - 1, 0:w - 1]
    if quad_mask is not None:
        keep = quad_mask.ravel()
        qy, qx = qy.ravel()[keep], qx.ravel()[keep]
    v0 = (qy * w + qx).ravel()
    quads = np.column_stack([v0, v0 + w, v0 + w + 1, v0 + 1]).astype(np.int32)   # CCW from above
    if len(quads) == 0:
        return None
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(verts))
    me.vertices.foreach_set('co', verts.ravel())
    me.loops.add(quads.size)
    me.loops.foreach_set('vertex_index', quads.ravel())
    me.polygons.add(len(quads))
    me.polygons.foreach_set('loop_start', np.arange(0, quads.size, 4, dtype=np.int32))
    if bpy.app.version < (4, 0, 0):
        me.polygons.foreach_set('loop_total', np.full(len(quads), 4, dtype=np.int32))
    ux0, uy0, ux1, uy1 = uv_bounds
    lv = verts[quads.ravel()]
    uv = me.uv_layers.new(name='UVMap')
    uv.data.foreach_set('uv', np.column_stack([(lv[:, 0] - ux0) / (ux1 - ux0),
                                               (lv[:, 1] - uy0) / (uy1 - uy0)]).astype(np.float32).ravel())
    me.update(calc_edges=True)
    me.validate()
    me.polygons.foreach_set('use_smooth', np.ones(len(quads), dtype=bool))
    nrm = NRM[j0:j1 + 1, i0:i1 + 1].reshape(-1, 3)
    try:
        me.normals_split_custom_set_from_vertices(nrm.tolist())
    except (AttributeError, RuntimeError):
        pass
    me.materials.append(material)
    ob = bpy.data.objects.new(name, me)
    scene.collection.objects.link(ob)
    return ob


overview = image_material('terrain', os.path.join(BASE, S['texture']['file']))
tex_bounds = S['texture'].get('bounds', [xmin, ymin, xmax, ymax])
tiles = S.get('tiles')
if tiles and tiles.get('detail'):
    tc = int(tiles['cells'])
    detail = {(t['tx'], t['ty']): t for t in tiles['detail']}
    # overview mesh: every quad that is not inside a detail tile
    qy, qx = np.mgrid[0:ny - 1, 0:nx - 1]
    in_detail = np.zeros((ny - 1, nx - 1), dtype=bool)
    for tx, ty in detail:
        in_detail[ty * tc:(ty + 1) * tc, tx * tc:(tx + 1) * tc] = True
    grid_mesh('terrain', 0, ny - 1, 0, nx - 1, ~in_detail, tex_bounds, overview)
    for (tx, ty), t in sorted(detail.items()):
        i0, j0 = tx * tc, ty * tc
        i1, j1 = min(i0 + tc, nx - 1), min(j0 + tc, ny - 1)
        bounds = (float(xs[i0]), float(ys[j1]), float(xs[i1]), float(ys[j0]))
        mat_t = image_material('detail_{}_{}'.format(tx, ty), os.path.join(BASE, t['file']))
        grid_mesh('detail_{}_{}'.format(tx, ty), j0, j1, i0, i1, None, bounds, mat_t)
    log('terrain with {} detail tiles'.format(len(detail)))
else:
    grid_mesh('terrain', 0, ny - 1, 0, nx - 1, None, tex_bounds, overview)
log('terrain {}x{} grid, {:.1f} s'.format(nx, ny, time.time() - t0))


# ------------------------------------------------------------------ route line
def emission_material(name, rgba, strength):
    m = bpy.data.materials.new(name)
    if bpy.app.version < (5, 0, 0):
        m.use_nodes = True
    nodes = m.node_tree.nodes
    nodes.clear()
    em = nodes.new('ShaderNodeEmission')
    em.inputs['Color'].default_value = rgba
    em.inputs['Strength'].default_value = strength
    outn = nodes.new('ShaderNodeOutputMaterial')
    if rgba[3] < 1.0:
        tr = nodes.new('ShaderNodeBsdfTransparent')
        mix = nodes.new('ShaderNodeMixShader')
        mix.inputs[0].default_value = rgba[3]
        m.node_tree.links.new(tr.outputs[0], mix.inputs[1])
        m.node_tree.links.new(em.outputs[0], mix.inputs[2])
        m.node_tree.links.new(mix.outputs[0], outn.inputs['Surface'])
        if hasattr(m, 'blend_method'):
            m.blend_method = 'BLEND'
    else:
        m.node_tree.links.new(em.outputs[0], outn.inputs['Surface'])
    return m


def hex_rgba(h, alpha=1.0):
    h = h.lstrip('#')
    srgb = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in srgb]
    return (*lin, alpha)


step = float(STY.get('line_sample', 10.0))                 # metres between curve points
samples = np.linspace(0, LENGTH, max(2, int(LENGTH / step) + 1))
px, py = along(samples)
pz = height(px, py) + float(STY.get('line_lift', 3.0))
line_w = float(STY['line_width'])                          # metres


def tube_mesh(name, xs_, ys_, zs_, dist_, radius, material, segs=8):
    """Static tube along the points. Every vertex carries 'dist' (metres
    along the route), so a shader can reveal the tube progressively
    without changing any geometry during the animation."""
    pts = np.column_stack([xs_, ys_, zs_]).astype(np.float64)
    tan = np.gradient(pts, axis=0)
    tan /= np.maximum(np.linalg.norm(tan, axis=1, keepdims=True), 1e-9)
    n1 = np.cross(tan, [0.0, 0.0, 1.0])
    n1[np.linalg.norm(n1, axis=1) < 1e-6] = (1.0, 0.0, 0.0)
    n1 /= np.linalg.norm(n1, axis=1, keepdims=True)
    n2 = np.cross(n1, tan)
    ang = np.linspace(0, 2 * np.pi, segs, endpoint=False)
    ring = (pts[:, None, :] + radius * (np.cos(ang)[None, :, None] * n1[:, None, :]
                                        + np.sin(ang)[None, :, None] * n2[:, None, :]))
    verts = ring.reshape(-1, 3).astype(np.float32)
    n = len(pts)
    i = np.repeat(np.arange(n - 1), segs)
    k = np.tile(np.arange(segs), n - 1)
    k1 = (k + 1) % segs
    quads = np.column_stack([i * segs + k, i * segs + k1,
                             (i + 1) * segs + k1, (i + 1) * segs + k]).astype(np.int32)
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(verts))
    me.vertices.foreach_set('co', verts.ravel())
    me.loops.add(quads.size)
    me.loops.foreach_set('vertex_index', quads.ravel())
    me.polygons.add(len(quads))
    me.polygons.foreach_set('loop_start', np.arange(0, quads.size, 4, dtype=np.int32))
    if bpy.app.version < (4, 0, 0):
        me.polygons.foreach_set('loop_total', np.full(len(quads), 4, dtype=np.int32))
    att = me.attributes.new('dist', 'FLOAT', 'POINT')            # exact route distance per ring
    att.data.foreach_set('value', np.repeat(np.asarray(dist_, dtype=np.float64), segs).astype(np.float32))
    me.update(calc_edges=True)
    me.validate()
    me.polygons.foreach_set('use_smooth', np.ones(len(quads), dtype=bool))
    me.materials.append(material)
    ob = bpy.data.objects.new(name, me)
    ob.visible_shadow = False                    # the line casts no shadow (and no shadow updates)
    scene.collection.objects.link(ob)
    return ob


def _transparent_ok(m):
    if hasattr(m, 'surface_render_method'):      # Eevee Next (4.2+)
        m.surface_render_method = 'DITHERED'
    elif hasattr(m, 'blend_method'):
        m.blend_method = 'HASHED'


def reveal_material(name, rgba, strength):
    """Emission where the vertex attribute 'dist' is below the animated
    'reveal' value, transparent beyond it."""
    m = bpy.data.materials.new(name)
    if bpy.app.version < (5, 0, 0):
        m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    em = nt.nodes.new('ShaderNodeEmission')
    em.inputs['Color'].default_value = rgba
    em.inputs['Strength'].default_value = strength
    tr = nt.nodes.new('ShaderNodeBsdfTransparent')
    mix = nt.nodes.new('ShaderNodeMixShader')
    attr = nt.nodes.new('ShaderNodeAttribute')
    attr.attribute_name = 'dist'
    reveal = nt.nodes.new('ShaderNodeValue')
    reveal.name = 'reveal'
    cmp = nt.nodes.new('ShaderNodeMath')
    cmp.operation = 'LESS_THAN'
    nt.links.new(attr.outputs['Fac'], cmp.inputs[0])
    nt.links.new(reveal.outputs[0], cmp.inputs[1])
    nt.links.new(cmp.outputs[0], mix.inputs[0])
    nt.links.new(tr.outputs[0], mix.inputs[1])
    nt.links.new(em.outputs[0], mix.inputs[2])
    out = nt.nodes.new('ShaderNodeOutputMaterial')
    nt.links.new(mix.outputs[0], out.inputs['Surface'])
    _transparent_ok(m)
    return m, reveal


trail_mat, trail_reveal = reveal_material('trail', hex_rgba(STY['line_color']), 2.0)
if STY.get('trail', True):
    trail = tube_mesh('trail', px, py, pz, samples, line_w / 2.0, trail_mat)
if STY.get('ghost', True):
    ghost_mat = emission_material('ghost', hex_rgba('#ffffff', 0.45), 1.0)
    _transparent_ok(ghost_mat)
    tube_mesh('ghost', px, py, pz, samples, line_w / 4.0, ghost_mat, segs=6)

head = None
if STY.get('marker', True):
    bpy.ops.mesh.primitive_uv_sphere_add(radius=line_w * 1.6, segments=24, ring_count=12)
    head = bpy.context.active_object
    head.name = 'head'
    head.visible_shadow = False
    head.data.materials.append(emission_material('head', hex_rgba(STY.get('marker_color', '#ffffff')), 4.0))

# ------------------------------------------------------------------ camera path
dist = float(CAM['distance'])            # metres behind the look-at point (horizontal)
cam_h = float(CAM['height'])             # metres above the look-at point
look = float(CAM['lookahead'])
smooth_m = float(CAM['heading_smooth'])
clear = float(CAM['clearance'])
smooth_f = max(1, int(round(float(CAM.get('smooth_seconds', 1.5)) * fps)))


def moving_average(a, k):
    if k <= 1:
        return a
    pad = np.pad(a, (k, k), mode='edge')
    ker = np.ones(2 * k + 1) / (2 * k + 1)
    return np.convolve(pad, ker, mode='same')[k:-k]


# A calm camera rig: the camera does not follow every wiggle of the route.
# 1. The route is smoothed along its length (Gaussian). The smoothing length
#    grows with the flight speed and the smoothing setting, but is at least
#    about the camera distance.
# 2. The look-at point and the viewing direction come from that smooth rig
#    line. It may deviate from the real route only so far that the head of
#    the trail stays well inside the picture.
# 3. Position, direction and heights are then smoothed over time.
move_s = max(n_move / fps, 1e-6)
speed = LENGTH / move_s                                      # route metres per video second
sigma = float(np.clip(0.5 * speed * float(CAM.get('smooth_seconds', 1.5)), 0.75 * dist, 3.0 * dist))
sigma = min(sigma, LENGTH / 4) if LENGTH > 0 else sigma
step = max(2.0, sigma / 12)
rs = np.arange(0.0, LENGTH + step, step)
rx, ry = along(rs)
half = int(np.ceil(3 * sigma / step))
ker = np.exp(-0.5 * (np.arange(-half, half + 1) * step / sigma) ** 2)
ker /= ker.sum()
srx = np.convolve(np.pad(rx, half, mode='reflect', reflect_type='odd'), ker, mode='valid')
sry = np.convolve(np.pad(ry, half, mode='reflect', reflect_type='odd'), ker, mode='valid')


def rig_at(d):
    d = np.clip(d, 0, LENGTH)
    return np.interp(d, rs, srx), np.interp(d, rs, sry)


def clamp_to(x, y, rx_, ry_, max_d):
    """Soft limit of the distance to (rx_, ry_): max_d * tanh(d / max_d).
    Smooth (no kinks) and never larger than max_d."""
    dx, dy = x - rx_, y - ry_
    dd = np.hypot(dx, dy)
    if max_d <= 0:
        return rx_.copy(), ry_.copy()
    k = np.where(dd > 1e-9, max_d * np.tanh(dd / max_d) / np.maximum(dd, 1e-9), 1.0)
    return rx_ + dx * k, ry_ + dy * k


ld = dists + look


def smoothed_route(sig):
    """Route smoothed along its length with a Gaussian of sigma sig metres."""
    st = max(1.0, sig / 12)
    d = np.arange(0.0, LENGTH + st, st)
    x, y = along(d)
    hw = int(np.ceil(3 * sig / st))
    kk = np.exp(-0.5 * (np.arange(-hw, hw + 1) * st / sig) ** 2)
    kk /= kk.sum()
    xs_ = np.convolve(np.pad(x, hw, mode='reflect', reflect_type='odd'), kk, mode='valid')
    ys_ = np.convolve(np.pad(y, hw, mode='reflect', reflect_type='odd'), kk, mode='valid')
    return lambda q: (np.interp(np.clip(q, 0, LENGTH), d, xs_), np.interp(np.clip(q, 0, LENGTH), d, ys_))


# Reference "near the route": lightly smoothed in SPACE (removes GPS noise and
# tiny zigzags, keeps the bends). Smoothing in time would smear kilometres of
# route at fast flights.
near = smoothed_route(max(0.12 * dist, 4 * step))
qx, qy = near(ld)
# allowed distance of the look-at point from the route: the head (behind the
# look-at point by `look`) must stay inside the picture
hfov2 = math.atan(18.0 / float(CAM.get('lens', 24)))           # half horizontal FOV, 36 mm sensor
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
tz = moving_average(height(tx, ty), smooth_f)
cx = tx - np.sin(hdg) * dist
cy = ty - np.cos(hdg) * dist
cz = tz + cam_h
# clearance: check the terrain under the camera and halfway to the target
for f in (0.0, 0.25, 0.5):
    gz = height(cx + (tx - cx) * f, cy + (ty - cy) * f)
    cz = np.maximum(cz, gz + clear)
cz = moving_average(cz, smooth_f)
for f in (0.0, 0.25, 0.5):                                 # smoothing must not undercut it
    gz = height(cx + (tx - cx) * f, cy + (ty - cy) * f)
    cz = np.maximum(cz, gz + clear)
log('camera rig: smoothing {:.0f} m, max. deviation {:.0f} m'.format(sigma, max_dev))

cam_data = bpy.data.cameras.new('camera')
cam_data.lens = float(CAM.get('lens', 28))
cam_data.sensor_fit = 'AUTO'                     # 36 mm across the larger image side
cam_data.clip_start = 1.0
cam_data.clip_end = float(max(xmax - xmin, ymax - ymin) * 3)
cam = bpy.data.objects.new('camera', cam_data)
cam.rotation_mode = 'QUATERNION'
scene.collection.objects.link(cam)
scene.camera = cam

hx, hy = along(dists)
hz = height(hx, hy) + float(STY.get('line_lift', 3.0)) + line_w * 1.2   # marker sits on the line
up = np.tile([0.0, 0.0, 1.0], (N, 1))


def nadir_height(ground_width):
    """Camera height above the ground at which a straight-down view shows
    ground_width metres across the image (Blender sensor fit AUTO)."""
    w_px, h_px = OUT['size']
    lens = float(CAM.get('lens', 28))
    across = ground_width if w_px >= h_px else ground_width * h_px / float(w_px)
    return across * lens / 36.0


if INTRO:
    sx, sy = float(hx[0]), float(hy[0])
    sz = float(height(sx, sy))
    alt_fade = np.array([nadir_height(float(w_)) for w_ in INTRO['fade_widths']])   # above the start
    rate = min(float(INTRO.get('rate', 0.0)), -1e-3)            # d ln(altitude)/dt, zooming in
    # continuation of the zoom: it starts with the rate of the 2D zoom and
    # decays smoothly, levelling out near the height of the chase camera
    # (never faster than within a third of the descent, so it does not stop)
    a_last = float(alt_fade[-1])
    a_chase = max(float(cz[0]) - sz, 1.0)
    span = max(np.log(a_last / a_chase), 0.0)
    tau = max(span / -rate, 0.35 * N_DESC / float(fps))
    k = np.arange(N_DESC)
    tsec = (k + 1) / float(fps)
    base_alt = np.exp(np.log(a_last) + rate * tau * (1.0 - np.exp(-tsec / tau)))
    t = k / float(max(N_DESC - 1, 1))
    w = t * t * t * (t * (t * 6 - 15) + 10)       # smoother step onto the chase camera
    zref = min(sz, float(cz[:N_DESC].min())) - 50.0
    lz0 = np.log(sz + base_alt - zref)
    lz1 = np.log(np.maximum(cz[:N_DESC] - zref, 1.0))
    bz = zref + np.exp(lz0 + (lz1 - lz0) * w)
    bx = sx + (cx[:N_DESC] - sx) * w
    by = sy + (cy[:N_DESC] - sy) * w
    soft = max(clear * 0.5, 10.0)                   # keep the clearance on the way down,
    for f in (0.0, 0.5):                            # as a soft limit (no kink in the motion)
        gz = height(bx + (tx[:N_DESC] - bx) * f, by + (ty[:N_DESC] - by) * f) + clear
        bz = gz + soft * np.logaddexp(0.0, (bz - gz) / soft)
    btx = sx + (tx[:N_DESC] - sx) * w
    bty = sy + (ty[:N_DESC] - sy) * w
    btz = sz + (tz[:N_DESC] - sz) * w
    # image "up": north at the start, turning with the current heading while tilting
    head_ang = np.unwrap(hdg[:N_DESC])
    head_ang = head_ang - 2 * np.pi * np.round(head_ang[0] / (2 * np.pi))   # start near north
    ang = head_ang * w
    bup = np.column_stack([(1 - w) * np.sin(ang), (1 - w) * np.cos(ang), w])
    cx[:N_DESC], cy[:N_DESC], cz[:N_DESC] = bx, by, bz
    tx[:N_DESC], ty[:N_DESC], tz[:N_DESC] = btx, bty, btz
    up[:N_DESC] = bup
    # cross-fade: straight above the start point, zooming like the 2D frames
    cx = np.concatenate([np.full(N_FADE, sx), cx])
    cy = np.concatenate([np.full(N_FADE, sy), cy])
    cz = np.concatenate([sz + alt_fade, cz])
    tx = np.concatenate([np.full(N_FADE, sx), tx])
    ty = np.concatenate([np.full(N_FADE, sy), ty])
    tz = np.concatenate([np.full(N_FADE, sz), tz])
    up = np.concatenate([np.tile([0.0, 1.0, 0.0], (N_FADE, 1)), up])
    dists = np.concatenate([np.zeros(N_PRE), dists])
    hx = np.concatenate([np.full(N_PRE, hx[0]), hx])
    hy = np.concatenate([np.full(N_PRE, hy[0]), hy])
    hz = np.concatenate([np.full(N_PRE, hz[0]), hz])
    log('intro: {} fade frames from {:.0f} m, descent blended into the first {} flight frames'.format(
        N_FADE, alt_fade[0], N_DESC))


def look_quaternion(eye, at, up_):
    """Camera rotation looking from eye to at, image up as close to up_ as
    possible (the camera looks along its local -Z, local +Y is up)."""
    f = np.asarray(at, float) - np.asarray(eye, float)
    f /= max(np.linalg.norm(f), 1e-9)
    r = np.cross(f, up_)
    if np.linalg.norm(r) < 1e-9:                                 # up parallel to view: any right
        r = np.cross(f, [0.0, 1.0, 0.0] if abs(f[1]) < 0.9 else [1.0, 0.0, 0.0])
    r /= np.linalg.norm(r)
    u = np.cross(r, f)
    m = Matrix(((r[0], u[0], -f[0]), (r[1], u[1], -f[1]), (r[2], u[2], -f[2])))
    return m.to_quaternion()


prev = None
for i in range(NT):
    fr = i
    cam.location = (cx[i], cy[i], cz[i])
    cam.keyframe_insert('location', frame=fr)
    q = look_quaternion((cx[i], cy[i], cz[i]), (tx[i], ty[i], tz[i]), up[i])
    if prev is not None and prev.dot(q) < 0:                    # no flips between keys
        q.negate()
    cam.rotation_quaternion = q
    cam.keyframe_insert('rotation_quaternion', frame=fr)
    prev = q
    trail_reveal.outputs[0].default_value = float(dists[i]) + 0.5
    trail_reveal.outputs[0].keyframe_insert('default_value', frame=fr)
    if head is not None:
        head.location = (hx[i], hy[i], hz[i])
        head.keyframe_insert('location', frame=fr)

# ------------------------------------------------------------------ light + sky
sun_data = bpy.data.lights.new('sun', 'SUN')
sun_data.energy = float(S.get('light', {}).get('sun_strength', 3.5))
sun_data.angle = math.radians(2.0)
sun = bpy.data.objects.new('sun', sun_data)
az = math.radians(float(S.get('light', {}).get('sun_azimuth', 225)))
el = math.radians(float(S.get('light', {}).get('sun_elevation', 35)))
sun.rotation_euler = (math.pi / 2 - el, 0, -az + math.pi)
scene.collection.objects.link(sun)

world = bpy.data.worlds.new('sky')
if bpy.app.version < (5, 0, 0):
    world.use_nodes = True
bg = world.node_tree.nodes.get('Background')
bg.inputs['Color'].default_value = hex_rgba(S.get('light', {}).get('sky', '#a9c8e8'))
bg.inputs['Strength'].default_value = 0.8
scene.world = world

# ------------------------------------------------------------------ render settings
engines = [e.identifier for e in bpy.types.RenderSettings.bl_rna.properties['engine'].enum_items]
want = OUT.get('engine', 'cycles').lower()
if want == 'eevee':
    scene.render.engine = next((e for e in ('BLENDER_EEVEE_NEXT', 'BLENDER_EEVEE') if e in engines), 'CYCLES')
else:
    scene.render.engine = 'CYCLES'
if scene.render.engine == 'CYCLES':
    scene.cycles.samples = int(OUT.get('samples', 32))
    scene.cycles.use_denoising = True
    # keep scene, BVH and textures between frames instead of rebuilding them
    scene.render.use_persistent_data = True
    device = 'CPU'
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        for backend in ('OPTIX', 'CUDA', 'HIP', 'ONEAPI', 'METAL'):
            try:
                prefs.compute_device_type = backend
            except TypeError:
                continue
            prefs.get_devices()
            gpus = [d for d in prefs.devices if d.type == backend]
            if gpus:
                for d in prefs.devices:
                    d.use = d.type == backend
                device = backend
                break
    except Exception as exc:          # noqa: BLE001 – fall back to CPU
        log('GPU setup failed: {}'.format(exc))
    scene.cycles.device = 'GPU' if device != 'CPU' else 'CPU'
    log('render engine CYCLES on {}'.format(device))
else:
    if hasattr(scene, 'eevee') and hasattr(scene.eevee, 'taa_render_samples'):
        scene.eevee.taa_render_samples = int(OUT.get('samples', 32))
    log('render engine {}'.format(scene.render.engine))

scene.render.resolution_x, scene.render.resolution_y = OUT['size']
scene.render.resolution_percentage = 100
scene.render.image_settings.file_format = 'PNG'
scene.view_settings.view_transform = 'Standard' if 'Standard' in [
    v.identifier for v in scene.view_settings.bl_rna.properties['view_transform'].enum_items] else 'Filmic'
out_dir = os.path.join(BASE, OUT.get('frames_dir', 'frames'))
os.makedirs(out_dir, exist_ok=True)
scene.render.filepath = os.path.join(out_dir, 'frame_')

if SAVE_BLEND:
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(BASE, 'flight.blend'))
    log('saved flight.blend')

# ------------------------------------------------------------------ render
# One animation render call: Blender keeps the scene loaded between frames.
# (A render call per frame rebuilds the scene each time and, with Eevee,
# gets slower and slower.) Progress is reported from render handlers.
first, last = FRAME_RANGE or (1, NT)           # 1-based on the command line
first, last = max(1, first), min(NT, last)
scene.frame_start, scene.frame_end = first - 1, last - 1
scene.render.filepath = os.path.join(out_dir, 'frame_')
scene.render.use_file_extension = True
if hasattr(scene.render, 'use_overwrite'):
    scene.render.use_overwrite = True


def rss_mb():
    try:
        with open('/proc/self/status') as fh:
            for line in fh:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return -1


_t = {'frame': time.time()}


def _pre(sc, *_):
    _t['frame'] = time.time()


def _written(sc, *_):
    log('frame {}/{} {:.2f} s, memory {} MB'.format(sc.frame_current + 1, NT,
                                                    time.time() - _t['frame'], rss_mb()))


bpy.app.handlers.render_pre.append(_pre)
bpy.app.handlers.render_write.append(_written)
log('rendering frames {}..{} of {} ({}x{}, {} fps)'.format(first, last, NT, *OUT['size'], fps))
t_all = time.time()
bpy.ops.render.render(animation=True)
log('done: {} frames in {:.1f} s'.format(last - first + 1, time.time() - t_all))
