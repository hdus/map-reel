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

Main dialog of the MapReel plugin.

Two modes:
  zoom  -- zoom from an overview to a target point
  route -- draw a line (route/track) progressively, camera static or following
"""

import glob
import math
import os

from qgis.core import (QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsDistanceArea, QgsGeometry, QgsPointXY, QgsProject,
                       QgsSettings)
from qgis.gui import (QgsColorButton, QgsFileWidget, QgsMapLayerComboBox,
                      QgsMapToolEmitPoint, QgsRubberBand, QgsVertexMarker)
from qgis.PyQt.QtCore import QProcess, QTimer, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                                 QDialogButtonBox, QDoubleSpinBox, QFormLayout,
                                 QGroupBox, QHBoxLayout, QLabel, QMessageBox,
                                 QProgressBar, QPushButton, QScrollArea, QSpinBox,
                                 QVBoxLayout, QWidget)

from .animation import (chain_lines, compute_frames, compute_route_frames,
                        cumulative, partial_line, point_at)
from .compat import (FILE_GET_DIR, FILE_GET_FILE, FRAME_NONE, GEOM_LINE, GEOM_POINT, MARKER_CROSS,
                     MSG_YES, PEN_DASH, PROC_FAILED_TO_START, PROC_NOT_RUNNING, ROLE_ACTION, ROLE_HELP,
                     ROLE_REJECT, SCROLL_OFF, raster_layer_filter)
from .flight3d import rig
from .flight3d.exporter import LocalFrame
from .flight3d.runner import FlightRunner
from .help import plugin_metadata, show_help
from .mapsize import UNIT_KM, UNIT_SCALE, MapSizeEdit
from .renderer import FrameRenderer
from .tools import find_blender, find_ffmpeg, resolve_program

FFMPEG_URL = 'https://ffmpeg.org/download.html'
BLENDER_URL = 'https://www.blender.org/download/'


def hint_label(html):
    """Red-bordered hint with clickable links (opened in the browser)."""
    lbl = QLabel(html)
    lbl.setWordWrap(True)
    lbl.setOpenExternalLinks(True)
    lbl.setStyleSheet('QLabel { color: #a00018; border-left: 3px solid #d0021b; padding-left: 6px; }')
    return lbl


MERC = QgsCoordinateReferenceSystem('EPSG:3857')
WGS84 = QgsCoordinateReferenceSystem('EPSG:4326')
SETTINGS = 'map_reel/'

PRESETS = ['1920x1080', '3840x2160', '1280x720', '1080x1920', '1080x1080']
DEFAULT_PRESET = PRESETS[0]

# Preview: quarter size, a third of the frame rate, fast render settings
PREVIEW_SCALE = 0.25
PREVIEW_FPS_DIV = 3
PREVIEW_DIR = 'preview'


class MapReelDialog(QDialog):

    def __init__(self, iface, parent=None):
        super().__init__(parent or iface.mainWindow())
        self.iface = iface
        self.canvas = iface.mapCanvas()
        version = plugin_metadata().get('version', '')
        self.setWindowTitle('MapReel {}'.format(version).strip())

        self.target = None        # QgsPointXY in EPSG:3857
        self.start_view = None    # (cx, cy, width, height) in EPSG:3857
        self.end_view = None      # (cx, cy) in EPSG:3857: end of the zoom without a target point
        self.route = None         # [(x, y), ...] in EPSG:3857
        self.renderer = None
        self.ffmpeg = None
        self.flight = None
        self.route_layer_id = None
        self._running = False
        self._prev_tool = None
        self._vmarker = None
        self._rubber = None
        self._cam_bands = []
        self._preview = False     # current job is a preview
        self._job_dir = ''        # output folder of the current job
        self._cam_timer = QTimer(self)
        self._cam_timer.setSingleShot(True)
        self._cam_timer.setInterval(200)
        self._cam_timer.timeout.connect(self._show_canvas_items)

        self.pick_tool = QgsMapToolEmitPoint(self.canvas)
        self.pick_tool.canvasClicked.connect(self._on_canvas_clicked)

        self._build_ui()
        self._load_settings()
        self._on_mode_changed()
        self.cb_mode.currentIndexChanged.connect(self._update_play)
        self.fw_out.fileChanged.connect(self._update_play)
        self._update_play()
        # camera path in the map follows the settings (debounced)
        for w in (self.sp_cam_dist, self.sp_lookahead, self.sp_smooth3d, self.sp_lens, self.sp_fps,
                  self.sp_dur, self.sp_hold0, self.sp_hold1):
            w.valueChanged.connect(self._schedule_cam_path)
        for w in (self.chk_campath, self.chk_route_rev):
            w.toggled.connect(self._schedule_cam_path)
        self.cb_ease.currentIndexChanged.connect(self._schedule_cam_path)
        # the end frame of a zoom without target point follows size and resolution
        self.sz_end.valueChanged.connect(self._schedule_cam_path)
        self.cb_size.currentIndexChanged.connect(self._schedule_cam_path)
        self.cb_unit.currentIndexChanged.connect(self._schedule_cam_path)
        self._update_end_label()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        # Settings live in a scroll area; info line, progress and buttons stay
        # visible below it, so the dialog fits on small screens.
        outer = QVBoxLayout(self)
        self.content = QWidget()
        lay = QVBoxLayout(self.content)
        lay.setContentsMargins(0, 0, 6, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(FRAME_NONE)
        self.scroll.setHorizontalScrollBarPolicy(SCROLL_OFF)
        self.scroll.setWidget(self.content)
        outer.addWidget(self.scroll)

        # Mode
        fl = QFormLayout()
        self.cb_mode = QComboBox()
        self.cb_mode.addItem(self.tr('Zoom to point'), 'zoom')
        self.cb_mode.addItem(self.tr('Animate route'), 'route')
        self.cb_mode.addItem(self.tr('3D flight (Blender)'), 'flight3d')
        self.cb_mode.currentIndexChanged.connect(self._on_mode_changed)
        fl.addRow(self.tr('Mode:'), self.cb_mode)
        lay.addLayout(fl)

        # --- zoom: target
        self.grp_target = QGroupBox(self.tr('Target point (optional)'))
        self.grp_target.setToolTip(self.tr('Without a target point the zoom ends at the end view '
                                           '(see View)'))
        gl = QVBoxLayout(self.grp_target)
        self.lbl_target = QLabel(self.tr('– not set yet –'))
        row = QHBoxLayout()
        b_sel = QPushButton(self.tr('From selection'))
        b_sel.setToolTip(self.tr('Selected feature of the active layer '
                                 '(or its only feature)'))
        b_sel.clicked.connect(self._target_from_selection)
        b_pick = QPushButton(self.tr('Click on map'))
        b_pick.clicked.connect(self._start_pick)
        b_clear = QPushButton(self.tr('Clear'))
        b_clear.setToolTip(self.tr('Remove the target point and zoom to the end view instead'))
        b_clear.clicked.connect(self._clear_target)
        row.addWidget(b_sel)
        row.addWidget(b_pick)
        row.addWidget(b_clear)
        gl.addWidget(self.lbl_target)
        gl.addLayout(row)
        lay.addWidget(self.grp_target)

        # --- zoom: views
        self.grp_view = QGroupBox(self.tr('View'))
        fl = QFormLayout(self.grp_view)
        self.lbl_start = QLabel(self.tr('current map view when rendering'))
        b_start = QPushButton(self.tr('Use current view as start'))
        b_start.clicked.connect(self._capture_start)
        fl.addRow(self.tr('Start:'), self.lbl_start)
        fl.addRow('', b_start)
        self.chk_start_size = QCheckBox(self.tr('Fixed start size:'))
        self.chk_start_size.setToolTip(self.tr('Start with this width or scale around the centre of '
                                               'the start view instead of the extent of the view'))
        self.sz_start = MapSizeEdit(500.0, tooltip=self.tr('Width or scale of the map at the start'))
        self.sz_start.sp_scale.setValue(5000000.0)
        self.chk_start_size.toggled.connect(self.sz_start.setEnabled)
        self.sz_start.setEnabled(False)
        fl.addRow(self.chk_start_size, self.sz_start)
        self.sz_end = MapSizeEdit(3.0, tooltip=self.tr('Real width (or scale) of the visible map '
                                                       'area at the end (measured at the target)'))
        b_end = QPushButton(self.tr('Use current view as end'))
        b_end.setToolTip(self.tr('Takes the size of the current map view; without a target point '
                                 'also its centre as the end of the zoom'))
        b_end.clicked.connect(self._capture_end)
        row = QHBoxLayout()
        row.addWidget(self.sz_end)
        row.addWidget(b_end)
        self.lbl_end = QLabel(self.tr('End width:'))
        fl.addRow(self.lbl_end, row)
        self.lbl_end_view = QLabel(self.tr('End: target point'))
        fl.addRow('', self.lbl_end_view)
        lay.addWidget(self.grp_view)

        # --- route
        self.grp_route = QGroupBox(self.tr('Route'))
        fl = QFormLayout(self.grp_route)
        self.lbl_route = QLabel(self.tr('– not set yet –'))
        b_route = QPushButton(self.tr('From selection'))
        b_route.setToolTip(self.tr('Selected line feature of the active layer '
                                   '(or its only feature), e.g. a GPX track. '
                                   'Several selected lines are joined into one route.'))
        b_route.clicked.connect(self._route_from_selection)
        self.chk_route_rev = QCheckBox(self.tr('Reverse direction'))
        fl.addRow(self.tr('Line:'), self.lbl_route)
        fl.addRow('', b_route)
        fl.addRow('', self.chk_route_rev)

        self.cb_camera = QComboBox()
        self.cb_camera.addItem(self.tr('Show whole route'), 'fit')
        self.cb_camera.addItem(self.tr('Follow the route'), 'follow')
        self.cb_camera.currentIndexChanged.connect(self._on_camera_changed)
        self.lbl_camera = QLabel(self.tr('Camera:'))
        fl.addRow(self.lbl_camera, self.cb_camera)

        self.sz_follow = MapSizeEdit(5.0, tooltip=self.tr('Real width (or scale) of the visible map '
                                                          'area while following the route'))
        self.b_follow = QPushButton(self.tr('From current view'))
        self.b_follow.clicked.connect(self._capture_follow)
        row = QHBoxLayout()
        row.addWidget(self.sz_follow)
        row.addWidget(self.b_follow)
        self.lbl_follow = QLabel(self.tr('View width:'))
        fl.addRow(self.lbl_follow, row)
        self.sp_smooth = self._dspin(0, 10, 1.0, ' s')
        self.sp_smooth.setToolTip(self.tr('Averages the camera movement over this '
                                          'time span to avoid jerky turns'))
        self.lbl_smooth = QLabel(self.tr('Camera smoothing:'))
        fl.addRow(self.lbl_smooth, self.sp_smooth)

        self.btn_line_color = QgsColorButton()
        self.btn_line_color.setColor(QColor('#e31a1c'))
        self.sp_line_width = QSpinBox()
        self.sp_line_width.setRange(1, 60)
        self.sp_line_width.setValue(6)
        self.sp_line_width.setSuffix(' px')
        row = QHBoxLayout()
        row.addWidget(self.btn_line_color)
        row.addWidget(self.sp_line_width)
        fl.addRow(self.tr('Line style:'), row)
        self.chk_ghost = QCheckBox(self.tr('Show whole route faintly'))
        fl.addRow('', self.chk_ghost)
        lay.addWidget(self.grp_route)
        self._build_flight_group(lay)

        # --- animation
        g = QGroupBox(self.tr('Animation'))
        fl = QFormLayout(g)
        self.sp_fps = QSpinBox()
        self.sp_fps.setRange(1, 120)
        self.sp_fps.setValue(25)
        self.sp_dur = self._dspin(0.5, 600, 6.0, ' s')
        self.sp_hold0 = self._dspin(0, 60, 1.0, ' s')
        self.sp_hold1 = self._dspin(0, 60, 1.5, ' s')
        self.cb_ease = QComboBox()
        for key, label in (('smooth', self.tr('Smooth (ease in/out)')),
                           ('smoother', self.tr('Smoother')),
                           ('linear', self.tr('Linear'))):
            self.cb_ease.addItem(label, key)
        self.chk_reverse = QCheckBox(self.tr('Reverse (zoom out from the point)'))
        fl.addRow(self.tr('Frames/s:'), self.sp_fps)
        fl.addRow(self.tr('Duration:'), self.sp_dur)
        fl.addRow(self.tr('Hold at start:'), self.sp_hold0)
        fl.addRow(self.tr('Hold at end:'), self.sp_hold1)
        fl.addRow(self.tr('Easing:'), self.cb_ease)
        fl.addRow('', self.chk_reverse)
        lay.addWidget(g)

        # --- output
        g = QGroupBox(self.tr('Output'))
        fl = QFormLayout(g)
        self.cb_size = QComboBox()
        labels = {
            '1920x1080': self.tr('Full HD 1920×1080'),
            '3840x2160': self.tr('4K 3840×2160'),
            '1280x720': self.tr('HD 1280×720'),
            '1080x1920': self.tr('Portrait 1080×1920'),
            '1080x1080': self.tr('Square 1080×1080'),
        }
        for key in PRESETS:
            self.cb_size.addItem(labels[key], key)
        self.fw_out = QgsFileWidget()
        self.fw_out.setStorageMode(FILE_GET_DIR)
        self.fw_out.setFilePath(os.path.expanduser('~/mapreel_frames'))
        row = QHBoxLayout()
        self.chk_marker = QCheckBox(self.tr('Draw marker'))
        self.chk_marker.setToolTip(self.tr('Zoom: marker at the target point. '
                                           'Route: marker at the head of the line.'))
        self.btn_color = QgsColorButton()
        self.btn_color.setColor(QColor('#e31a1c'))
        self.sp_msize = QSpinBox()
        self.sp_msize.setRange(4, 200)
        self.sp_msize.setValue(28)
        self.sp_msize.setSuffix(' px')
        row.addWidget(self.chk_marker)
        row.addWidget(self.btn_color)
        row.addWidget(self.sp_msize)
        self.chk_mp4 = QCheckBox(self.tr('Also create MP4 (ffmpeg)'))
        self.chk_mp4.setChecked(True)            # default on; off when ffmpeg is missing
        self.ffmpeg_exe = find_ffmpeg()
        self.lbl_ffmpeg = hint_label(
            self.tr('ffmpeg was not found, MP4 export is off; the PNG frames are still written. '
                    'Install ffmpeg (<a href="{}">ffmpeg.org</a>) and restart QGIS.').format(FFMPEG_URL))
        if not self.ffmpeg_exe:
            self.chk_mp4.setChecked(False)
            self.chk_mp4.setEnabled(False)
            self.chk_mp4.setToolTip(self.tr('ffmpeg not found'))
        self.lbl_ffmpeg.setVisible(not self.ffmpeg_exe)
        fl.addRow(self.tr('Resolution:'), self.cb_size)
        self.cb_unit = QComboBox()
        self.cb_unit.addItem(self.tr('Width in km'), UNIT_KM)
        self.cb_unit.addItem(self.tr('Scale 1:N'), UNIT_SCALE)
        self.cb_unit.setToolTip(self.tr('How map sizes are entered for all zooms. The scale refers to '
                                        'the true ground scale of the picture at 96 dpi; the same '
                                        'scale covers a larger area in a larger video.'))
        self.cb_unit.currentIndexChanged.connect(self._on_unit_changed)
        fl.addRow(self.tr('Map size as:'), self.cb_unit)
        self.chk_stable = QCheckBox(self.tr('Smooth map rendering (no jitter)'))
        self.chk_stable.setChecked(True)
        self.chk_stable.setToolTip(self.tr('Renders a few large map images and cuts the frames out of '
                                           'them with sub-pixel accuracy: no jittering tiles, symbols '
                                           'or labels, and much faster. Off: every frame is rendered '
                                           'by QGIS on its own.'))
        fl.addRow('', self.chk_stable)
        fl.addRow(self.tr('Folder:'), self.fw_out)
        fl.addRow('', row)
        fl.addRow('', self.chk_mp4)
        fl.addRow('', self.lbl_ffmpeg)
        lay.addWidget(g)

        self.lbl_info = QLabel()
        self.lbl_info.setWordWrap(True)
        lay.addStretch(1)
        outer.addWidget(self.lbl_info)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        outer.addWidget(self.progress)

        self.buttons = QDialogButtonBox()
        self.btn_render = self.buttons.addButton(self.tr('Render'), ROLE_ACTION)
        self.btn_preview = self.buttons.addButton(self.tr('Preview'), ROLE_ACTION)
        self.btn_preview.setToolTip(self.tr('Quick test: quarter size, a third of the frames, fast '
                                            'render settings; written to the subfolder "preview" and '
                                            'played right away'))
        self.btn_preview.clicked.connect(lambda: self._render(preview=True))
        self.btn_cancel = self.buttons.addButton(self.tr('Cancel'), ROLE_ACTION)
        self.btn_play = self.buttons.addButton(self.tr('Play video'), ROLE_ACTION)
        self.btn_play.setToolTip(self.tr('Open the MP4 in the default video player'))
        self.btn_play.clicked.connect(self._play_video)
        self.btn_close = self.buttons.addButton(self.tr('Close'), ROLE_REJECT)
        self.btn_help = self.buttons.addButton(self.tr('Help'), ROLE_HELP)
        self.btn_help.clicked.connect(lambda: show_help(self))
        self.btn_cancel.setVisible(False)
        self.btn_render.clicked.connect(lambda: self._render(preview=False))
        self.btn_cancel.clicked.connect(self._cancel)
        self.btn_close.clicked.connect(self.reject)
        outer.addWidget(self.buttons)

    def _build_flight_group(self, lay):
        self.grp_flight = QGroupBox(self.tr('3D flight'))
        fl = QFormLayout(self.grp_flight)
        self.cb_dem = QgsMapLayerComboBox()
        self.cb_dem.setFilters(raster_layer_filter())
        self.cb_dem.setToolTip(self.tr('Elevation model for the terrain, e.g. SRTM'))
        fl.addRow(self.tr('Elevation model:'), self.cb_dem)
        self.sp_margin = self._kmspin(3.0)
        self.sp_margin.setToolTip(self.tr('Terrain shown around the route'))
        fl.addRow(self.tr('Surroundings:'), self.sp_margin)
        self.cb_tex = QComboBox()
        for px in (4096, 8192, 16384):
            self.cb_tex.addItem('{} px'.format(px), px)
        self.cb_tex.setToolTip(self.tr('Resolution of the map draped on the terrain. '
                                       'Larger = sharper, but slower to export.'))
        fl.addRow(self.tr('Map texture:'), self.cb_tex)
        self.cb_detail = QComboBox()
        self.cb_detail.addItem(self.tr('Off'), 0.0)
        for res in (2.0, 1.5, 1.0, 0.5):
            self.cb_detail.addItem(self.tr('{} m per pixel').format(res), res)
        self.cb_detail.setToolTip(self.tr('Extra high-resolution map tiles in a corridor along the '
                                          'route, where the camera is close to the ground. Finer = '
                                          'sharper foreground, but more export time and memory.'))
        fl.addRow(self.tr('Detail along route:'), self.cb_detail)
        self.sp_vscale = self._dspin(0.5, 5.0, 1.5, ' ×')
        self.sp_vscale.setToolTip(self.tr('Vertical exaggeration of the terrain'))
        fl.addRow(self.tr('Exaggeration:'), self.sp_vscale)

        def mspin(lo, hi, val, tip):
            sp = QSpinBox()
            sp.setRange(lo, hi)
            sp.setValue(val)
            sp.setSuffix(' m')
            sp.setToolTip(tip)
            return sp

        self.sp_cam_dist = mspin(20, 50000, 700, self.tr('Horizontal distance of the camera '
                                                         'behind the point it looks at'))
        self.sp_cam_height = mspin(0, 20000, 250, self.tr('Camera height above that point'))
        self.sp_lookahead = mspin(0, 20000, 120, self.tr('The camera looks at a point this far '
                                                         'ahead of the head of the line'))
        self.sp_clear = mspin(0, 5000, 100, self.tr('Minimum height of the camera above the terrain'))
        row = QHBoxLayout()
        row.addWidget(self.sp_cam_dist)
        row.addWidget(QLabel(self.tr('height')))
        row.addWidget(self.sp_cam_height)
        fl.addRow(self.tr('Camera distance:'), row)
        row = QHBoxLayout()
        row.addWidget(self.sp_lookahead)
        row.addWidget(QLabel(self.tr('clearance')))
        row.addWidget(self.sp_clear)
        fl.addRow(self.tr('Look ahead:'), row)
        self.sp_lens = QSpinBox()
        self.sp_lens.setRange(10, 200)
        self.sp_lens.setValue(24)
        self.sp_lens.setSuffix(' mm')
        self.sp_lens.setToolTip(self.tr('Focal length: small = wide angle'))
        self.sp_smooth3d = self._dspin(0, 10, 1.5, ' s')
        self.sp_smooth3d.setToolTip(self.tr('Averages the camera movement over this '
                                            'time span to avoid jerky turns'))
        row = QHBoxLayout()
        row.addWidget(self.sp_lens)
        row.addWidget(QLabel(self.tr('smoothing')))
        row.addWidget(self.sp_smooth3d)
        fl.addRow(self.tr('Lens:'), row)
        self.sp_line_m = mspin(1, 2000, 20, self.tr('Width of the route line in the terrain'))
        fl.addRow(self.tr('Line width:'), self.sp_line_m)
        self.chk_trail = QCheckBox(self.tr('Show the growing track'))
        self.chk_trail.setChecked(True)
        self.chk_trail.setToolTip(self.tr('Off: the camera flies along the route without drawing it'))
        fl.addRow(self.tr('Track:'), self.chk_trail)
        self.chk_campath = QCheckBox(self.tr('Show the camera path in the map'))
        self.chk_campath.setToolTip(self.tr('Blue: camera, orange: look-at point, grey: line of sight '
                                            'every second. Updated while you change the settings.'))
        fl.addRow(self.tr('Camera path:'), self.chk_campath)
        self.chk_reuse = QCheckBox(self.tr('Reuse the export when terrain and map are unchanged'))
        self.chk_reuse.setChecked(True)
        self.chk_reuse.setToolTip(self.tr('Camera, timing and render settings can then be changed '
                                          'without exporting terrain and map texture again'))
        fl.addRow(self.tr('Export:'), self.chk_reuse)

        # intro: 2D zoom from far away onto the start, then the camera descends into the flight
        self.chk_intro = QCheckBox(self.tr('First zoom in from far away to the start of the route'))
        self.chk_intro.setToolTip(self.tr('A map zoom from an overview (e.g. the whole country) onto '
                                          'the start point; it cross-fades into a view straight down '
                                          'in 3D, from which the camera descends into the flight.'))
        fl.addRow(self.tr('Intro:'), self.chk_intro)
        self.sz_intro = MapSizeEdit(800.0, km_range=(5.0, 5000.0), decimals=0,
                                    tooltip=self.tr('Width (or scale) of the map at the beginning '
                                                    'of the zoom'))
        self.sz_intro.sp_scale.setValue(5000000.0)
        self.sp_intro_dur = self._dspin(1, 60, 6.0, ' s')
        self.sp_intro_dur.setToolTip(self.tr('Duration of the zoom'))
        self.sp_descent = self._dspin(0.5, 30, 4.0, ' s')
        self.sp_descent.setToolTip(self.tr('Duration of the descent from the view straight down '
                                           'into the chase position'))
        row = QHBoxLayout()
        row.addWidget(self.sz_intro)
        row.addWidget(QLabel(self.tr('zoom')))
        row.addWidget(self.sp_intro_dur)
        row.addWidget(QLabel(self.tr('descent')))
        row.addWidget(self.sp_descent)
        self.lbl_intro = QLabel(self.tr('Start width:'))
        fl.addRow(self.lbl_intro, row)
        self.chk_intro.toggled.connect(self._on_intro_toggled)
        self._on_intro_toggled(False)

        self.fw_blender = QgsFileWidget()
        self.fw_blender.setStorageMode(FILE_GET_FILE)
        self.fw_blender.setFilePath(find_blender())
        self.fw_blender.setToolTip(self.tr('Blender executable (version 4.2 or newer)'))
        fl.addRow(self.tr('Blender:'), self.fw_blender)
        self.lbl_blender = hint_label(
            self.tr('Blender was not found. The 3D flight needs Blender 4.2 or newer: '
                    '<a href="{}">download it from blender.org</a>, install it and choose the '
                    'program file here.').format(BLENDER_URL))
        fl.addRow('', self.lbl_blender)
        self.fw_blender.fileChanged.connect(self._check_blender)
        self._check_blender()
        self.cb_engine = QComboBox()
        self.cb_engine.addItem(self.tr('Cycles (best quality, GPU if available)'), 'cycles')
        self.cb_engine.addItem(self.tr('Eevee (fast, needs a graphics card)'), 'eevee')
        self.sp_samples = QSpinBox()
        self.sp_samples.setRange(1, 4096)
        self.sp_samples.setValue(32)
        self.sp_samples.setToolTip(self.tr('Cycles samples per pixel (denoised)'))
        row = QHBoxLayout()
        row.addWidget(self.cb_engine)
        row.addWidget(self.sp_samples)
        fl.addRow(self.tr('Render engine:'), row)
        lay.addWidget(self.grp_flight)

    @staticmethod
    def _guess_dem():
        """A single-band raster that looks like an elevation model (not a basemap)."""
        from qgis.core import QgsRasterLayer
        rasters = [lyr for lyr in QgsProject.instance().mapLayers().values()
                   if isinstance(lyr, QgsRasterLayer) and lyr.isValid()
                   and lyr.bandCount() == 1 and lyr.providerType() != 'wms']
        keys = ('srtm', 'dem', 'dtm', 'dhm', 'dgm', 'höhe', 'hoehe', 'elev', 'mnt', 'mdt')
        named = [lyr for lyr in rasters if any(k in lyr.name().lower() for k in keys)]
        return (named or rasters or [None])[0]

    def _fit_to_screen(self):
        """Size the dialog to its content, but never beyond the screen."""
        self.content.adjustSize()
        hint = self.content.sizeHint()
        bottom = (self.buttons.sizeHint().height() + self.lbl_info.sizeHint().height()
                  + self.progress.sizeHint().height() + 48)
        screen = self.screen() if hasattr(self, 'screen') and self.screen() else None
        if screen is None:
            screen = QApplication.primaryScreen()
        avail = screen.availableGeometry()
        width = min(hint.width() + self.scroll.verticalScrollBar().sizeHint().width() + 40,
                    int(avail.width() * 0.9))
        height = min(hint.height() + bottom, int(avail.height() * 0.9))
        self.resize(max(width, self.width()) if self.isVisible() else width, height)
        # keep the window on screen (title bar reachable)
        if self.isVisible():
            geo = self.frameGeometry()
            if geo.bottom() > avail.bottom() or geo.top() < avail.top():
                self.move(geo.left(), max(avail.top(), avail.bottom() - geo.height()))

    @staticmethod
    def _dspin(lo, hi, val, suffix):
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setDecimals(1)
        s.setSingleStep(0.5)
        s.setValue(val)
        s.setSuffix(suffix)
        return s

    @staticmethod
    def _kmspin(val):
        s = QDoubleSpinBox()
        s.setRange(0.01, 20000)
        s.setDecimals(2)
        s.setSuffix(' km')
        s.setValue(val)
        return s

    def _mode(self):
        return self.cb_mode.currentData()

    def _size_edits(self):
        return (self.sz_start, self.sz_end, self.sz_follow, self.sz_intro)

    def _width_px(self):
        """Image width of the final video (also for a preview, so it shows
        the same map area)."""
        return int(self.cb_size.currentData().split('x')[0])

    def _on_unit_changed(self, *_args):
        unit = self.cb_unit.currentData()
        for edit in self._size_edits():
            edit.set_unit(unit, self._width_px())
        scale = unit == UNIT_SCALE
        self.chk_start_size.setText(self.tr('Fixed start scale:') if scale else self.tr('Fixed start size:'))
        self.lbl_end.setText(self.tr('End scale:') if scale else self.tr('End width:'))
        self.lbl_follow.setText(self.tr('View scale:') if scale else self.tr('View width:'))
        self.lbl_intro.setText(self.tr('Start scale:') if scale else self.tr('Start width:'))

    def _on_mode_changed(self, *_args):
        mode = self._mode()
        zoom, flight = mode == 'zoom', mode == 'flight3d'
        self.grp_target.setVisible(zoom)
        self.grp_view.setVisible(zoom)
        self.chk_reverse.setVisible(zoom)
        self.grp_route.setVisible(not zoom)
        self.grp_flight.setVisible(flight)
        # 2D route camera and pixel line width do not apply to the 3D flight
        for w in (self.lbl_camera, self.cb_camera, self.lbl_follow, self.sz_follow,
                  self.b_follow, self.lbl_smooth, self.sp_smooth, self.sp_line_width):
            w.setVisible(not flight)
        self.sp_msize.setVisible(not flight)
        self._on_camera_changed()
        self._show_canvas_items()
        self._fit_to_screen()

    def _on_camera_changed(self, *_args):
        follow = self.cb_camera.currentData() == 'follow'
        for w in (self.lbl_follow, self.sz_follow, self.b_follow,
                  self.lbl_smooth, self.sp_smooth):
            w.setEnabled(follow)

    # ------------------------------------------------------- transforms
    def _to_merc(self, crs):
        return QgsCoordinateTransform(crs, MERC, QgsProject.instance())

    def _canvas_crs(self):
        return self.canvas.mapSettings().destinationCrs()

    @staticmethod
    def _lat_of(merc_y):
        return math.degrees(2 * math.atan(math.exp(merc_y / 6378137.0)) - math.pi / 2)

    def _km_to_merc(self, km, merc_y):
        return km * 1000.0 / math.cos(math.radians(self._lat_of(merc_y)))

    def _merc_to_km(self, width, merc_y):
        return width * math.cos(math.radians(self._lat_of(merc_y))) / 1000.0

    # ------------------------------------------------------------ selection
    def _selected_feature(self):
        layer = self.iface.activeLayer()
        if layer is None or not hasattr(layer, 'selectedFeatures'):
            self._warn(self.tr('Please activate a vector layer in the Layers panel.'))
            return None, None
        feats = layer.selectedFeatures()
        if not feats:
            feats = list(layer.getFeatures())
        if len(feats) != 1:
            self._warn(self.tr('{} features found – please select exactly '
                               'one feature.').format(len(feats)))
            return None, None
        geom = feats[0].geometry()
        if geom is None or geom.isEmpty():
            self._warn(self.tr('Feature has no geometry.'))
            return None, None
        return layer, geom

    # ------------------------------------------------------------ target
    def _set_target(self, pt_merc):
        self.target = pt_merc
        ll = QgsCoordinateTransform(MERC, WGS84, QgsProject.instance()).transform(pt_merc)
        self.lbl_target.setText('{:.6f}, {:.6f} (lon, lat)'.format(ll.x(), ll.y()))
        self._update_end_label()
        self._show_canvas_items()

    def _clear_target(self):
        self.target = None
        self.lbl_target.setText(self.tr('– not set yet –'))
        self._update_end_label()
        self._show_canvas_items()

    def _update_end_label(self):
        if self.target is not None:
            text = self.tr('End: centred on the target point')
        elif self.end_view is not None:
            text = self.tr('End: centre of the captured end view')
        else:
            text = self.tr('End: set a target point or use a map view as end')
        self.lbl_end_view.setText(text)

    def _zoom_end(self):
        """Centre of the end of the zoom: the target point, else the end view."""
        if self.target is not None:
            return self.target.x(), self.target.y()
        return self.end_view

    def _target_from_selection(self):
        layer, geom = self._selected_feature()
        if layer is None:
            return
        if geom.type() == GEOM_POINT:
            pt = geom.centroid().asPoint()
        else:
            pt = geom.pointOnSurface().asPoint()
        self._set_target(self._to_merc(layer.crs()).transform(pt))

    def _start_pick(self):
        self._prev_tool = self.canvas.mapTool()
        self.canvas.setMapTool(self.pick_tool)
        self.lbl_info.setText(self.tr('Click on the map to set the target point …'))

    def _on_canvas_clicked(self, point, _button):
        self._set_target(self._to_merc(self._canvas_crs()).transform(QgsPointXY(point)))
        if self._prev_tool is not None:
            self.canvas.setMapTool(self._prev_tool)
        else:
            self.canvas.unsetMapTool(self.pick_tool)
        self.lbl_info.setText('')

    # ------------------------------------------------------------- route
    def _route_from_selection(self):
        layer = self.iface.activeLayer()
        if layer is None or not hasattr(layer, 'selectedFeatures'):
            self._warn(self.tr('Please activate a vector layer in the Layers panel.'))
            return
        feats = layer.selectedFeatures()
        if not feats:
            feats = list(layer.getFeatures())
            if len(feats) != 1:
                self._warn(self.tr('{} features found – please select the line '
                                   'features of the route.').format(len(feats)))
                return
        if layer.geometryType() != GEOM_LINE:
            self._warn(self.tr('The selected feature is not a line.'))
            return

        da = QgsDistanceArea()
        da.setSourceCrs(layer.crs(), QgsProject.instance().transformContext())
        da.setEllipsoid(QgsProject.instance().ellipsoid() or 'EPSG:7030')
        to_merc = self._to_merc(layer.crs())

        parts = []
        length_km = 0.0
        for f in feats:
            geom = f.geometry()
            if geom is None or geom.isEmpty():
                continue
            length_km += da.measureLength(geom) / 1000.0
            g = QgsGeometry(geom)
            g.transform(to_merc)
            if g.isMultipart():
                parts.extend([(p.x(), p.y()) for p in part] for part in g.asMultiPolyline())
            else:
                parts.append([(p.x(), p.y()) for p in g.asPolyline()])
        try:
            coords, gaps = chain_lines(parts)
        except ValueError:
            self._warn(self.tr('The line has too few vertices.'))
            return

        self.route = coords
        self.route_layer_id = layer.id()
        text = self.tr('{} – {:.1f} km, {} vertices').format(
            layer.name(), length_km, len(coords))
        if len(feats) > 1:
            text += '\n' + self.tr('{} lines joined').format(len(feats))
        if gaps:
            gap_km = self._merc_to_km(sum(gaps), self._route_center_y())
            msg = self.tr('{} gaps bridged with straight lines ({:.2f} km)')
            text += '\n' + msg.format(len(gaps), gap_km)
        self.lbl_route.setText(text)
        self._show_canvas_items()

    def _route_coords(self):
        return list(reversed(self.route)) if self.chk_route_rev.isChecked() else list(self.route)

    def _route_center_y(self):
        ys = [c[1] for c in self.route]
        return (min(ys) + max(ys)) / 2

    def _capture_follow(self):
        cx, cy, w, _h = self._canvas_view_merc()
        y = self._route_center_y() if self.route else cy
        self.sz_follow.set_km(self._merc_to_km(w, y), self._width_px())

    # ------------------------------------------------------ canvas items
    def _show_canvas_items(self):
        self._remove_canvas_items()
        tr = QgsCoordinateTransform(MERC, self._canvas_crs(), QgsProject.instance())
        if self._mode() == 'zoom' and self.target is not None:
            m = QgsVertexMarker(self.canvas)
            m.setCenter(tr.transform(self.target))
            m.setIconType(MARKER_CROSS)
            m.setIconSize(18)
            m.setPenWidth(3)
            m.setColor(QColor('#e31a1c'))
            self._vmarker = m
        if self._mode() == 'zoom' and self.target is None and self.end_view is not None:
            w_px, h_px = (int(v) for v in self.cb_size.currentData().split('x'))
            cx, cy = self.end_view
            w = self._km_to_merc(self.sz_end.width_km(w_px), cy)
            h = w * h_px / float(w_px)
            ring = [QgsPointXY(cx - w / 2, cy - h / 2), QgsPointXY(cx + w / 2, cy - h / 2),
                    QgsPointXY(cx + w / 2, cy + h / 2), QgsPointXY(cx - w / 2, cy + h / 2),
                    QgsPointXY(cx - w / 2, cy - h / 2)]
            b = QgsRubberBand(self.canvas, GEOM_LINE)
            b.setColor(QColor('#e31a1c'))
            b.setWidth(2)
            b.setLineStyle(PEN_DASH)
            b.setToGeometry(QgsGeometry.fromPolylineXY(ring), MERC)
            self._cam_bands.append(b)
        if self._mode() in ('route', 'flight3d') and self.route:
            rb = QgsRubberBand(self.canvas, GEOM_LINE)
            rb.setColor(QColor(227, 26, 28, 160))
            rb.setWidth(4)
            line = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in self.route])
            rb.setToGeometry(line, MERC)
            self._rubber = rb
        if self._mode() == 'flight3d' and self.route and self.chk_campath.isChecked():
            self._show_camera_path()

    def _schedule_cam_path(self, *_args):
        self._cam_timer.start()          # signal arguments must not become the interval

    def _show_camera_path(self):
        """Camera path, look-at path and lines of sight of the 3D flight,
        computed with the same rig as in Blender (horizontal positions)."""
        try:
            coords = self._route_coords()
            frame = LocalFrame(coords, MERC)
            route = rig.Route(frame.to_local(coords, MERC))
            fps = self.sp_fps.value()
            dists = rig.head_distances(route.length, fps, self.sp_dur.value(), self.sp_hold0.value(),
                                       self.sp_hold1.value(), self.cb_ease.currentData())
            cam = {'distance': float(self.sp_cam_dist.value()),
                   'lookahead': float(self.sp_lookahead.value()),
                   'smooth_seconds': self.sp_smooth3d.value(), 'lens': float(self.sp_lens.value())}
            path = rig.chase_path(route, dists, fps, self.sp_dur.value(), cam)
        except Exception:                            # noqa: BLE001 – drawing aid only
            return
        tr = QgsCoordinateTransform(frame.crs, self._canvas_crs(), QgsProject.instance())
        ox, oy = frame.origin

        def pts(xs, ys):
            return [tr.transform(QgsPointXY(float(x) + ox, float(y) + oy)) for x, y in zip(xs, ys)]

        def band(color, width, dashed=False):
            b = QgsRubberBand(self.canvas, GEOM_LINE)
            b.setColor(QColor(color))
            b.setWidth(width)
            if dashed:
                b.setLineStyle(PEN_DASH)
            self._cam_bands.append(b)
            return b

        step = max(1, len(dists) // 1500)               # enough points for a smooth line
        cam_line = band('#1f78b4', 3)
        cam_line.setToGeometry(QgsGeometry.fromPolylineXY(pts(path['cx'][::step], path['cy'][::step])),
                               None)
        look_line = band('#ff7f00', 2, dashed=True)
        look_line.setToGeometry(QgsGeometry.fromPolylineXY(pts(path['tx'][::step], path['ty'][::step])),
                                None)
        sight = band('#606060', 1)
        lines = [pts([path['cx'][i], path['tx'][i]], [path['cy'][i], path['ty'][i]])
                 for i in range(0, len(dists), fps)]
        sight.setToGeometry(QgsGeometry.fromMultiPolylineXY(lines), None)

    def _remove_canvas_items(self):
        if self._vmarker is not None:
            self.canvas.scene().removeItem(self._vmarker)
            self._vmarker = None
        if self._rubber is not None:
            self.canvas.scene().removeItem(self._rubber)
            self._rubber = None
        for b in self._cam_bands:
            self.canvas.scene().removeItem(b)
        self._cam_bands = []

    # ------------------------------------------------------------- views
    def _canvas_view_merc(self):
        r = self._to_merc(self._canvas_crs()).transformBoundingBox(self.canvas.extent())
        return r.center().x(), r.center().y(), r.width(), r.height()

    def _capture_start(self):
        self.start_view = self._canvas_view_merc()
        km = self._merc_to_km(self.start_view[2], self.start_view[1])
        self.lbl_start.setText(self.tr('captured (width ≈ {} km)').format(round(km)))

    def _capture_end(self):
        cx, cy, w, _h = self._canvas_view_merc()
        self.end_view = (cx, cy)
        self._update_end_label()
        self._show_canvas_items()
        y = self.target.y() if self.target else cy
        self.sz_end.set_km(self._merc_to_km(w, y), self._width_px())

    # ------------------------------------------------------------ render
    def _style(self):
        return {
            'line_color': self.btn_line_color.color(),
            'line_width': self._px(self.sp_line_width.value()),
            'marker_color': self.btn_color.color(),
            'marker_size': self._px(self.sp_msize.value()) if self.chk_marker.isChecked() else 0,
        }

    def _zoom_job(self, aspect):
        end = self._zoom_end()
        if end is None:
            self._warn(self.tr('Please set a target point or use a map view as end.'))
            return None
        cx, cy, sw, sh = self.start_view or self._canvas_view_merc()
        w0 = max(sw, sh / aspect)            # output frame covers the start view
        if self.chk_start_size.isChecked():  # fixed size around the centre of the start view
            w0 = self._km_to_merc(self.sz_start.width_km(self._width_px()), cy)
        w1 = self._km_to_merc(self.sz_end.width_km(self._width_px()), end[1])
        extents = compute_frames(
            start=(cx, cy, w0),
            target=end,
            end_width=w1, aspect=aspect,
            fps=self._fps(), seconds=self.sp_dur.value(),
            hold_start=self.sp_hold0.value(), hold_end=self.sp_hold1.value(),
            easing=self.cb_ease.currentData(),
            reverse=self.chk_reverse.isChecked())
        overlays = None
        if self.chk_marker.isChecked() and self.target is not None:   # no marker for an end view
            overlays = [{'point': (self.target.x(), self.target.y())}] * len(extents)
        return extents, overlays, self._style(), 'zoom.mp4'

    def _route_job(self, aspect):
        if not self.route:
            self._warn(self.tr('Please select a route (line feature) first.'))
            return None
        coords = self._route_coords()
        frames = compute_route_frames(
            coords, aspect,
            fps=self._fps(), seconds=self.sp_dur.value(),
            hold_start=self.sp_hold0.value(), hold_end=self.sp_hold1.value(),
            easing=self.cb_ease.currentData(),
            camera=self.cb_camera.currentData(),
            follow_width=self._km_to_merc(self.sz_follow.width_km(self._width_px()), self._route_center_y()),
            smooth=self.sp_smooth.value())
        cum = cumulative(coords)
        marker = self.chk_marker.isChecked()
        extents, overlays = [], []
        for extent, d in frames:
            extents.append(extent)
            ov = {'line': partial_line(coords, cum, d)}
            if marker:
                ov['point'] = point_at(coords, cum, d)[0]
            overlays.append(ov)
        style = self._style()
        if self.chk_ghost.isChecked():
            style['ghost'] = coords
        return extents, overlays, style, 'route.mp4'

    def _fps(self):
        """Frame rate of the current job (reduced for a preview)."""
        fps = self.sp_fps.value()
        return max(4, int(round(fps / float(PREVIEW_FPS_DIV)))) if self._preview else fps

    def _px(self, value):
        """Line widths and marker sizes in pixels, scaled for a preview."""
        return max(1, int(round(value * PREVIEW_SCALE))) if self._preview else value

    def _render(self, preview=False):
        out_dir = self.fw_out.filePath().strip()
        if not out_dir:
            self._warn(self.tr('Please choose an output folder.'))
            return
        self._preview = bool(preview)
        width, height = (int(v) for v in self.cb_size.currentData().split('x'))
        if self._preview:
            out_dir = os.path.join(out_dir, PREVIEW_DIR)
            width = max(320, int(round(width * PREVIEW_SCALE / 2)) * 2)
            height = max(180, int(round(height * PREVIEW_SCALE / 2)) * 2)
        self._job_dir = out_dir
        if self._mode() == 'flight3d':
            self._render_flight(out_dir, width, height)
            return
        aspect = height / float(width)
        job = self._zoom_job(aspect) if self._mode() == 'zoom' else self._route_job(aspect)
        if job is None:
            return
        extents, overlays, style, self._mp4_name = job
        if self._preview:
            self._mp4_name = 'preview.mp4'

        if not self._prepare_out_dir(out_dir):
            return

        self._save_settings()
        self.renderer = FrameRenderer(
            layers=self.canvas.layers(), crs=MERC, size=(width, height),
            frames=extents, out_dir=out_dir,
            background=self.canvas.canvasColor(),
            overlays=overlays, style=style, parent=self, stable=self.chk_stable.isChecked())
        self.renderer.progress.connect(self._on_progress)
        self.renderer.finished.connect(self._on_finished)

        self._busy(True)
        self.progress.setRange(0, len(extents))
        self.progress.setValue(0)
        self.lbl_info.setText(self.tr('Rendering {} frames …').format(len(extents)))
        self.renderer.start()

    def _prepare_out_dir(self, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        old = sorted(glob.glob(os.path.join(out_dir, 'frame_*.png')))
        if old and not self._preview:          # the preview folder is replaced without asking
            res = QMessageBox.question(
                self, self.tr('MapReel'),
                self.tr('Delete {} existing frame_*.png files in this folder?').format(len(old)))
            if res != MSG_YES:
                return False
            for f in old:
                os.remove(f)
        return True

    def _render_flight(self, out_dir, width, height):
        if not self.route:
            self._warn(self.tr('Please select a route (line feature) first.'))
            return
        dem = self.cb_dem.currentLayer()
        if dem is None:
            self._warn(self.tr('Please choose an elevation model.'))
            return
        blender = resolve_program(self.fw_blender.filePath())        # also Blender.app on macOS
        if not blender:
            self._warn(self.tr('Blender was not found. Install Blender 4.2 or newer '
                               'and choose the program file.'))
            return
        if not self._prepare_out_dir(out_dir):
            return
        skip = {dem.id(), self.route_layer_id}
        tex_layers = [lyr for lyr in self.canvas.layers() if lyr.id() not in skip]
        params = {
            'margin': self.sp_margin.value() * 1000.0,
            'texture_px': self.cb_tex.currentData(),
            'detail_res': self.cb_detail.currentData(),
            # in 500 m steps, so small camera changes keep the export reusable
            'corridor': max(800.0, math.ceil(1.5 * self.sp_cam_dist.value() / 500.0) * 500.0),
            'vertical_scale': self.sp_vscale.value(),
            'fps': self._fps(),
            'duration': self.sp_dur.value(),
            'hold_start': self.sp_hold0.value(),
            'hold_end': self.sp_hold1.value(),
            'easing': self.cb_ease.currentData(),
            'cam_distance': float(self.sp_cam_dist.value()),
            'cam_height': float(self.sp_cam_height.value()),
            'lookahead': float(self.sp_lookahead.value()),
            'clearance': float(self.sp_clear.value()),
            'smooth': self.sp_smooth3d.value(),
            'lens': float(self.sp_lens.value()),
            'line_color': self.btn_line_color.color().name(),
            'line_width': float(self.sp_line_m.value()),
            'ghost': self.chk_ghost.isChecked(),
            'marker': self.chk_marker.isChecked(),
            'marker_color': self.btn_color.color().name(),
            'size': (width, height),
            'engine': self.cb_engine.currentData(),
            'samples': self.sp_samples.value(),
            'trail': self.chk_trail.isChecked(),
            'intro': self.chk_intro.isChecked(),
            'intro_width': self.sz_intro.width_km(self._width_px()) * 1000.0,
            'intro_seconds': self.sp_intro_dur.value(),
            'descent_seconds': self.sp_descent.value(),
            'line_px': self._px(self.sp_line_width.value()),
            'marker_px': self._px(self.sp_msize.value()),
            'reuse_export': self.chk_reuse.isChecked(),
            'stable': self.chk_stable.isChecked(),
        }
        if self._preview:
            # fast: smaller map texture, no detail tiles, few samples
            params['texture_px'] = min(params['texture_px'], 4096)
            params['detail_res'] = 0
            params['samples'] = min(params['samples'], 8 if params['engine'] == 'cycles' else 4)
        self._save_settings()
        self._mp4_name = 'preview.mp4' if self._preview else 'flight.mp4'
        self.flight = FlightRunner(
            blender=blender, out_dir=out_dir, route=self._route_coords(), route_crs=MERC,
            dem_layer=dem, tex_layers=tex_layers, params=params,
            background=self.canvas.canvasColor(), parent=self)
        self.flight.progress.connect(self._on_flight_progress)
        self.flight.status.connect(self.lbl_info.setText)
        self.flight.finished.connect(self._on_finished)
        self._busy(True)
        self.progress.setRange(0, 0)
        self.flight.start()

    def _on_flight_progress(self, done, total):
        self.progress.setRange(0, total)
        self.progress.setValue(done)

    def _on_progress(self, done, total):
        self.progress.setValue(done)

    def _on_finished(self, ok, msg):
        out_dir = self._job_dir or self.fw_out.filePath()
        if not ok and self._mode() == 'flight3d' and self._running:
            self._busy(False)
            self.progress.setRange(0, 1)
            self.progress.setValue(0)
            self.lbl_info.setText(self.tr('3D flight failed.'))
            self._warn(msg)
            return
        want_mp4 = self._preview or self.chk_mp4.isChecked()
        if ok and want_mp4 and self.ffmpeg_exe:
            self._run_ffmpeg(out_dir)
            return
        self._busy(False)
        self.lbl_info.setText('{} → {}'.format(msg, out_dir))

    def _run_ffmpeg(self, out_dir):
        mp4 = os.path.join(out_dir, self._mp4_name)
        args = ['-y', '-framerate', str(self._fps()),
                '-i', os.path.join(out_dir, 'frame_%04d.png'),
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '18',
                '-vf', 'pad=ceil(iw/2)*2:ceil(ih/2)*2', mp4]
        self.lbl_info.setText(self.tr('Creating MP4 …'))
        self.progress.setRange(0, 0)
        self.ffmpeg = QProcess(self)
        self.ffmpeg.finished.connect(lambda code, _st: self._on_ffmpeg_done(code, mp4))
        self.ffmpeg.errorOccurred.connect(self._on_ffmpeg_error)
        self.ffmpeg.start(self.ffmpeg_exe, args)

    def _on_ffmpeg_done(self, code, mp4):
        self._busy(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        if code == 0:
            self.lbl_info.setText(self.tr('Done: {}').format(mp4))
            self._update_play()
            if self._preview:
                self._open_video(mp4)
        else:
            err = bytes(self.ffmpeg.readAllStandardError()).decode(errors='replace')
            self.lbl_info.setText(self.tr('ffmpeg error (frames are complete anyway).'))
            self._warn(err[-1500:])

    def _on_ffmpeg_error(self, error):
        if error == PROC_FAILED_TO_START and self._running:
            self._busy(False)
            self.lbl_info.setText(self.tr('ffmpeg error (frames are complete anyway).'))

    def _stop_all(self):
        """Stop rendering / ffmpeg and reset the UI immediately, without
        waiting for any finished signal from the job or the process."""
        if self.renderer is not None:
            for sig, slot in ((self.renderer.progress, self._on_progress),
                              (self.renderer.finished, self._on_finished)):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            self.renderer.cancel()
        if self.flight is not None:
            for sig, slot in ((self.flight.progress, self._on_flight_progress),
                              (self.flight.finished, self._on_finished)):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            self.flight.cancel()
        if self.ffmpeg is not None:
            try:
                self.ffmpeg.finished.disconnect()
                self.ffmpeg.errorOccurred.disconnect()
            except (TypeError, RuntimeError):
                pass
            if self.ffmpeg.state() != PROC_NOT_RUNNING:
                self.ffmpeg.kill()
        self._busy(False)

    def _cancel(self):
        self._stop_all()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.lbl_info.setText(self.tr('Cancelled'))

    def _busy(self, busy):
        self._running = busy
        self.progress.setVisible(True)
        self.btn_render.setEnabled(not busy)
        self.btn_preview.setEnabled(not busy)
        self.btn_cancel.setVisible(busy)
        self._update_play()

    MP4_NAMES = {'zoom': 'zoom.mp4', 'route': 'route.mp4', 'flight3d': 'flight.mp4'}

    def _mp4_path(self):
        name = self.MP4_NAMES.get(self._mode(), '')
        out_dir = self.fw_out.filePath().strip()
        return os.path.join(out_dir, name) if name and out_dir else ''

    def _update_play(self, *_args):
        """The play button is active when the MP4 of the current mode exists
        in the output folder and nothing is being rendered."""
        path = self._mp4_path()
        self.btn_play.setEnabled(bool(path) and os.path.isfile(path) and not self._running)

    def _play_video(self):
        path = self._mp4_path()
        if not path or not os.path.isfile(path):
            self._update_play()
            return
        self._open_video(path)

    def _open_video(self, path):
        # default player of the operating system (Windows, macOS, Linux)
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self._warn(self.tr('No program to play videos was found for {}').format(path))

    # --------------------------------------------------------- settings
    def _save_settings(self):
        s = QgsSettings()
        values = {
            'mode': self.cb_mode.currentData(),
            'fps': self.sp_fps.value(),
            'duration': self.sp_dur.value(),
            'hold_start': self.sp_hold0.value(),
            'hold_end': self.sp_hold1.value(),
            'end_km': self.sz_end.values()[0], 'end_scale': self.sz_end.values()[1],
            'start_fixed': self.chk_start_size.isChecked(),
            'start_km': self.sz_start.values()[0], 'start_scale': self.sz_start.values()[1],
            'size_unit': self.cb_unit.currentData(),
            'easing': self.cb_ease.currentData(),
            'size': self.cb_size.currentData(),
            'out_dir': self.fw_out.filePath(),
            'marker': self.chk_marker.isChecked(),
            'marker_color': self.btn_color.color().name(),
            'marker_size': self.sp_msize.value(),
            'mp4': self.chk_mp4.isChecked(),
            'camera': self.cb_camera.currentData(),
            'follow_km': self.sz_follow.values()[0], 'follow_scale': self.sz_follow.values()[1],
            'smooth': self.sp_smooth.value(),
            'line_color': self.btn_line_color.color().name(),
            'line_width': self.sp_line_width.value(),
            'ghost': self.chk_ghost.isChecked(),
            'dem_layer': self.cb_dem.currentLayer().id() if self.cb_dem.currentLayer() else '',
            'margin_km': self.sp_margin.value(),
            'texture_px': self.cb_tex.currentData(),
            'detail_res': self.cb_detail.currentData(),
            'vscale': self.sp_vscale.value(),
            'cam_distance': self.sp_cam_dist.value(),
            'cam_height': self.sp_cam_height.value(),
            'lookahead': self.sp_lookahead.value(),
            'clearance': self.sp_clear.value(),
            'lens': self.sp_lens.value(),
            'smooth3d': self.sp_smooth3d.value(),
            'line_m': self.sp_line_m.value(),
            'blender': self.fw_blender.filePath(),
            'engine': self.cb_engine.currentData(),
            'samples': self.sp_samples.value(),
            'trail': self.chk_trail.isChecked(),
            'camera_path': self.chk_campath.isChecked(),
            'stable': self.chk_stable.isChecked(),
            'reuse_export': self.chk_reuse.isChecked(),
            'intro': self.chk_intro.isChecked(),
            'intro_km': self.sz_intro.values()[0], 'intro_scale': self.sz_intro.values()[1],
            'intro_seconds': self.sp_intro_dur.value(),
            'descent_seconds': self.sp_descent.value(),
        }
        for key, val in values.items():
            s.setValue(SETTINGS + key, val)

    def _load_settings(self):
        s = QgsSettings()

        def combo(cb, key, default):
            idx = cb.findData(s.value(SETTINGS + key, default))
            cb.setCurrentIndex(max(idx, 0))

        combo(self.cb_mode, 'mode', 'zoom')
        combo(self.cb_ease, 'easing', 'smooth')
        combo(self.cb_size, 'size', DEFAULT_PRESET)
        combo(self.cb_camera, 'camera', 'fit')
        self.sp_fps.setValue(s.value(SETTINGS + 'fps', 25, type=int))
        self.sp_dur.setValue(s.value(SETTINGS + 'duration', 6.0, type=float))
        self.sp_hold0.setValue(s.value(SETTINGS + 'hold_start', 1.0, type=float))
        self.sp_hold1.setValue(s.value(SETTINGS + 'hold_end', 1.5, type=float))
        self.sz_end.set_values(s.value(SETTINGS + 'end_km', 3.0, type=float),
                               s.value(SETTINGS + 'end_scale', 25000.0, type=float))
        self.sz_follow.set_values(s.value(SETTINGS + 'follow_km', 5.0, type=float),
                                  s.value(SETTINGS + 'follow_scale', 50000.0, type=float))
        self.sz_start.set_values(s.value(SETTINGS + 'start_km', 500.0, type=float),
                                 s.value(SETTINGS + 'start_scale', 5000000.0, type=float))
        self.chk_start_size.setChecked(s.value(SETTINGS + 'start_fixed', False, type=bool))
        self.sp_smooth.setValue(s.value(SETTINGS + 'smooth', 1.0, type=float))
        self.sp_line_width.setValue(s.value(SETTINGS + 'line_width', 6, type=int))
        self.btn_line_color.setColor(QColor(s.value(SETTINGS + 'line_color', '#e31a1c')))
        self.chk_ghost.setChecked(s.value(SETTINGS + 'ghost', True, type=bool))
        out = s.value(SETTINGS + 'out_dir', '')
        if out:
            self.fw_out.setFilePath(out)
        self.chk_marker.setChecked(s.value(SETTINGS + 'marker', False, type=bool))
        self.btn_color.setColor(QColor(s.value(SETTINGS + 'marker_color', '#e31a1c')))
        self.sp_msize.setValue(s.value(SETTINGS + 'marker_size', 28, type=int))
        if self.chk_mp4.isEnabled():
            self.chk_mp4.setChecked(s.value(SETTINGS + 'mp4', True, type=bool))
        dem = QgsProject.instance().mapLayer(s.value(SETTINGS + 'dem_layer', '')) or self._guess_dem()
        if dem is not None:
            self.cb_dem.setLayer(dem)
        self.sp_margin.setValue(s.value(SETTINGS + 'margin_km', 3.0, type=float))
        self.cb_tex.setCurrentIndex(max(0, self.cb_tex.findData(
            s.value(SETTINGS + 'texture_px', 8192, type=int))))
        combo(self.cb_engine, 'engine', 'cycles')
        self.cb_detail.setCurrentIndex(max(0, self.cb_detail.findData(
            s.value(SETTINGS + 'detail_res', 1.5, type=float))))
        self.sp_vscale.setValue(s.value(SETTINGS + 'vscale', 1.5, type=float))
        self.sp_cam_dist.setValue(s.value(SETTINGS + 'cam_distance', 700, type=int))
        self.sp_cam_height.setValue(s.value(SETTINGS + 'cam_height', 250, type=int))
        self.sp_lookahead.setValue(s.value(SETTINGS + 'lookahead', 120, type=int))
        self.sp_clear.setValue(s.value(SETTINGS + 'clearance', 100, type=int))
        self.sp_lens.setValue(s.value(SETTINGS + 'lens', 24, type=int))
        self.sp_smooth3d.setValue(s.value(SETTINGS + 'smooth3d', 1.5, type=float))
        self.sp_line_m.setValue(s.value(SETTINGS + 'line_m', 20, type=int))
        self.sp_samples.setValue(s.value(SETTINGS + 'samples', 32, type=int))
        self.chk_trail.setChecked(s.value(SETTINGS + 'trail', True, type=bool))
        self.chk_campath.setChecked(s.value(SETTINGS + 'camera_path', False, type=bool))
        self.chk_stable.setChecked(s.value(SETTINGS + 'stable', True, type=bool))
        self.chk_reuse.setChecked(s.value(SETTINGS + 'reuse_export', True, type=bool))
        self.chk_intro.setChecked(s.value(SETTINGS + 'intro', False, type=bool))
        self.sz_intro.set_values(s.value(SETTINGS + 'intro_km', 800.0, type=float),
                                 s.value(SETTINGS + 'intro_scale', 5000000.0, type=float))
        unit = s.value(SETTINGS + 'size_unit', UNIT_KM)
        idx = self.cb_unit.findData(unit)
        if idx >= 0:               # values are stored per unit: no conversion on loading
            for edit in self._size_edits():
                edit.show_unit(unit)
            self.cb_unit.blockSignals(True)
            self.cb_unit.setCurrentIndex(idx)
            self.cb_unit.blockSignals(False)
            self._on_unit_changed()
        self.sp_intro_dur.setValue(s.value(SETTINGS + 'intro_seconds', 6.0, type=float))
        self.sp_descent.setValue(s.value(SETTINGS + 'descent_seconds', 4.0, type=float))
        blender = s.value(SETTINGS + 'blender', '')
        if blender and resolve_program(blender):      # a saved path that still exists
            self.fw_blender.setFilePath(blender)
        self._check_blender()

    # ------------------------------------------------------------- misc
    def _on_intro_toggled(self, on):
        for w in (self.sz_intro, self.sp_intro_dur, self.sp_descent, self.lbl_intro):
            w.setEnabled(bool(on))

    def _check_blender(self, *_args):
        """Red field and a visible hint while no usable Blender is set."""
        ok = bool(resolve_program(self.fw_blender.filePath()))
        self.fw_blender.lineEdit().setStyleSheet('' if ok else 'border: 2px solid #d0021b;')
        self.lbl_blender.setVisible(not ok)

    def _warn(self, text):
        QMessageBox.warning(self, self.tr('MapReel'), text)

    def _cleanup(self):
        if self.canvas.mapTool() is self.pick_tool:
            self.canvas.unsetMapTool(self.pick_tool)
        self._remove_canvas_items()
        self._save_settings()

    def closeEvent(self, event):
        # Window close button: stop a running job instead of refusing to close
        if self._running:
            self._stop_all()
        self._cleanup()
        super().closeEvent(event)

    def reject(self):
        # Close button and Esc key
        if self._running:
            self._stop_all()
        try:
            self._cleanup()
        finally:
            super().reject()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_to_screen()
        self._show_canvas_items()
