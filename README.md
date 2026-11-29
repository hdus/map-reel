# MapReel

**Map videos straight from QGIS.** MapReel is a QGIS plugin that renders map
animations as a PNG sequence and MP4, ready for Kdenlive, Shotcut, DaVinci
Resolve or any other video editor.

![3D flight rendered with MapReel](https://www.kappasys.ch/mapreel/media/poster.jpg)

Product page with example videos and the full help in four languages:
<https://www.kappasys.ch/mapreel/>

## Features

| Mode | What it does |
|---|---|
| **Zoom to point** | Smooth zoom from the current map view to a point you click in the map. Every frame is rendered at its own scale, so XYZ basemaps such as OpenStreetMap stay sharp. |
| **Animate route** | Draws a line (e.g. a GPX track) progressively. Several selected lines are chained into one route. The camera shows the whole route or follows the head of the line. |
| **3D flight** | Chase camera behind the growing trail over an elevation model (e.g. SRTM), rendered with Blender in the background. The QGIS map is draped on the terrain, with sharp detail tiles along the route and a calm camera that evens out a restless track. |

- Output: PNG frames plus optional MP4 (ffmpeg), resolutions up to 4K
- Ease-in/ease-out, optional marker, line style, faint preview of the whole route
- User interface and help in English, German, French and Spanish
- Runs on QGIS 3 (Qt5) and QGIS 4 (Qt6)

## Requirements

| Software | Version | Needed for |
|---|---|---|
| QGIS | 3.22 or newer, including 4.x | all modes |
| ffmpeg | in `PATH` | MP4 export |
| Blender | 4.2 or newer | 3D flight |
| Elevation model | single-band raster, e.g. SRTM 30 m | 3D flight |
| GPU | recommended (NVIDIA, AMD, Intel, Apple) | 3D flight |

## Installation

1. Download the ZIP from the [product page](https://www.kappasys.ch/mapreel/).
2. In QGIS: *Plugins → Manage and Install Plugins → Install from ZIP*.
3. MapReel appears in the *Plugins* menu and the plugins toolbar.

MapReel is currently marked as experimental: enable *Show also experimental
plugins* in the plugin manager settings.

For development, link or clone the repository into your QGIS profile as
`python/plugins/map_reel`, e.g. on Linux:

```bash
git clone git@github.com:hdus/map-reel.git \
  ~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/map_reel
```

## Usage

1. Make the basemap, the route and all layers that should appear in the video
   visible in QGIS.
2. Open *Plugins → MapReel*, choose the mode and set the target point, the
   line or the elevation model.
3. Set duration, frame rate, resolution and output folder, then *Render*.
4. Import the PNG sequence or the MP4 into your video editor.

The complete manual is available in the plugin via the *Help* button.

### 3D flight in short

QGIS exports the elevation model, the map texture and detail tiles along the
route in the UTM zone of the route. Blender is started in the background
(`blender -b`) and renders the flight with Eevee or Cycles in chunks of
100 frames; progress is shown in the dialog and logged to `blender.log` in the
output folder. Blender itself never has to be operated.

## Project layout

```
plugin.py            menu, toolbar, translator
dialog.py            main dialog
renderer.py          frame renderer for zoom and route modes
animation.py         camera paths, easing, route chaining
help.py, help/       integrated help (de/en/fr/es)
compat.py            Qt5/Qt6 and QGIS 3/4 compatibility
flight3d/            3D flight: export (exporter.py, utm.py),
                     Blender process (runner.py), Blender scene (blender_flight.py)
i18n/                translations (.ts sources, compiled .qm)
```

## Translations

The `.ts` files in `i18n/` are the translation sources, the `.qm` files are
what QGIS loads. After changing user-visible strings:

```bash
pyside6-lupdate -no-obsolete plugin.py dialog.py renderer.py help.py flight3d/runner.py \
  -ts i18n/map_reel_de.ts i18n/map_reel_fr.ts i18n/map_reel_es.ts
linguist i18n/map_reel_de.ts          # translate (Qt Linguist)
pyside6-lrelease i18n/*.ts
```

`pylupdate5` / `lrelease` from Qt5 work the same way.

## Code quality

```bash
flake8 --max-line-length=110 .
bandit -q -r .
```

## License

Copyright 2026 Dr. Horst Duester, [Kappasys](https://www.kappasys.ch).

This program is free software; you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation; either version 2 of the License, or (at your option) any later
version. See [LICENSE](LICENSE).

Map data and elevation models are subject to the licences of their providers,
e.g. © OpenStreetMap contributors (ODbL), SRTM: NASA/USGS. Please credit them
in your videos.
