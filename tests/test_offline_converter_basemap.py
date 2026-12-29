"""
/***************************************************************************
 QFieldSync
                              -------------------
        begin                : 2026
        copyright            : (C) 2026 by OPENGIS.ch
        email                : info@opengis.ch
 ***************************************************************************/

/***************************************************************************
 *                                                                         *
 *   This program is free software; you can redistribute it and/or modify  *
 *   it under the terms of the GNU General Public License as published by  *
 *   the Free Software Foundation; either version 2 of the License, or     *
 *   (at your option) any later version.                                   *
 *                                                                         *
 ***************************************************************************/
"""

import gc
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from qgis.analysis import QgsNativeAlgorithms
from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsGeometry,
    QgsLayerTreeModel,
    QgsMapThemeCollection,
    QgsProcessingParameters,
    QgsProject,
    QgsRectangle,
    QgsReferencedRectangle,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas
from qgis.PyQt.QtCore import QCoreApplication, QEvent, QThreadPool
from qgis.testing import start_app

from libqfieldsync.offline_converter import OfflineConverter
from libqfieldsync.offliners import PythonMiniOffliner
from libqfieldsync.project import BaseMapType, ProjectConfig

# Cleaning up the application is turned off to avoid segfaults upon exiting tests
start_app(cleanup=False)


def _create_gpkg_polygon_layer(
    gpkg_path: Path, name: str, crs_authid: str, rect: QgsRectangle
) -> QgsVectorLayer:
    mem = QgsVectorLayer(f"Polygon?crs={crs_authid}&field=id:integer", name, "memory")
    feature = QgsFeature(mem.fields())
    feature.setAttribute("id", 1)
    feature.setGeometry(QgsGeometry.fromRect(rect))
    mem.dataProvider().addFeature(feature)

    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = name
    QgsVectorFileWriter.writeAsVectorFormatV3(
        mem, str(gpkg_path), QgsProject.instance().transformContext(), options
    )
    layer = QgsVectorLayer(f"{gpkg_path}|layername={name}", name, "ogr")
    assert layer.isValid()
    return layer


def _read_mbtiles_info(mbtiles_path: Path) -> tuple[list[float], int]:
    connection = sqlite3.connect(str(mbtiles_path))
    try:
        metadata = dict(
            connection.execute("SELECT name, value FROM metadata").fetchall()
        )
        tile_count = connection.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
    finally:
        connection.close()

    return [float(v) for v in metadata["bounds"].split(",")], tile_count


class OfflineConverterBasemapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        registry = QgsApplication.instance().processingRegistry()
        if registry.createAlgorithmById("native:tilesxyzmbtiles") is None:
            registry.addProvider(QgsNativeAlgorithms())

    @classmethod
    def tearDownClass(cls):
        QgsProject.instance().clear()
        for widget in QgsApplication.allWidgets():
            if isinstance(widget, QgsMapCanvas):
                widget.waitWhileRendering()

        QThreadPool.globalInstance().waitForDone()
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QgsCoordinateTransform.invalidateCache()

    def setUp(self):
        QgsProject.instance().clear()
        self.source_dir = Path(tempfile.mkdtemp())
        self.target_dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        QgsProject.instance().clear()
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        shutil.rmtree(self.source_dir)
        shutil.rmtree(self.target_dir)

    def _make_basemap_converter(
        self,
        subdir: str,
        project_crs: str,
        layer_crs: str,
        aoi_crs: str,
        aoi_rect: QgsRectangle,
        base_map_type: BaseMapType,
    ) -> tuple[OfflineConverter, Path]:
        project = QgsProject.instance()
        project.clear()
        project.setCrs(QgsCoordinateReferenceSystem(project_crs))

        layer_rect = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem(aoi_crs),
            QgsCoordinateReferenceSystem(layer_crs),
            project,
        ).transformBoundingBox(aoi_rect)
        layer = _create_gpkg_polygon_layer(
            self.source_dir.joinpath(f"{subdir}.gpkg"),
            "baselayer",
            layer_crs,
            layer_rect,
        )
        project.addMapLayer(layer)

        config = ProjectConfig(project)
        config.create_base_map = True
        config.base_map_type = base_map_type
        config.base_map_tiles_min_zoom_level = 10
        config.base_map_tiles_max_zoom_level = 10
        config.base_map_tile_size = 256

        if base_map_type == BaseMapType.SINGLE_LAYER:
            config.base_map_layer = layer.id()
        else:
            root = project.layerTreeRoot()
            record = QgsMapThemeCollection.createThemeFromCurrentState(
                root, QgsLayerTreeModel(root)
            )
            project.mapThemeCollection().insert("basemap_theme", record)
            config.base_map_theme = "basemap_theme"

        export_dir = self.target_dir.joinpath(subdir)
        export_dir.mkdir(parents=True, exist_ok=True)
        converter = OfflineConverter(
            project,
            str(export_dir.joinpath("project_qfield.qgs")),
            QgsGeometry.fromRect(aoi_rect).asWkt(),
            aoi_crs,
            [],
            PythonMiniOffliner(),
        )
        return converter, export_dir.joinpath("basemap.mbtiles")

    def _run_and_assert_basemap(
        self,
        converter: OfflineConverter,
        mbtiles_path: Path,
        expected_crs: str,
        expected_rect: QgsRectangle,
        direct_extent: Optional[QgsRectangle] = None,
        base_map_type: Optional[BaseMapType] = None,
    ) -> None:
        registry = QgsApplication.instance().processingRegistry()
        real_create = registry.createAlgorithmById
        is_referenced = False
        crs_authid: Optional[str] = None
        resolved_3857: Optional[QgsRectangle] = None

        def _spy_create(alg_id: str):
            alg = real_create(alg_id)
            if alg_id == "native:tilesxyzmbtiles" and alg is not None:
                original_run = alg.run

                def _spy_run(params, context, feedback):
                    nonlocal is_referenced, crs_authid, resolved_3857
                    try:
                        extent = params["EXTENT"]
                        is_referenced = isinstance(extent, QgsReferencedRectangle)
                        if is_referenced:
                            crs_authid = extent.crs().authid()

                        resolved = QgsProcessingParameters.parameterAsExtent(
                            alg.parameterDefinition("EXTENT"),
                            {"EXTENT": extent},
                            context,
                            QgsCoordinateReferenceSystem("EPSG:3857"),
                        )
                        resolved_3857 = QgsRectangle(resolved)
                        return original_run(params, context, feedback)
                    finally:
                        del alg.run

                alg.run = _spy_run

            return alg

        req_patch = patch.object(
            OfflineConverter, "_export_basemap_requirements_check", return_value=True
        )
        reg_patch = patch.object(
            registry, "createAlgorithmById", side_effect=_spy_create
        )
        with req_patch, reg_patch:
            if direct_extent is not None and base_map_type is not None:
                ok = converter._export_basemap_as_mbtiles(direct_extent, base_map_type)
            else:
                ok = converter._export_basemap()

        self.assertTrue(ok)
        self.assertTrue(is_referenced)
        self.assertEqual(crs_authid, expected_crs)
        self.assertIsNotNone(resolved_3857)
        if resolved_3857 is None:
            return

        project = QgsProject.instance()
        expected_3857 = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem(expected_crs),
            QgsCoordinateReferenceSystem("EPSG:3857"),
            project,
        ).transformBoundingBox(expected_rect)
        for actual, expected in (
            (resolved_3857.xMinimum(), expected_3857.xMinimum()),
            (resolved_3857.yMinimum(), expected_3857.yMinimum()),
            (resolved_3857.xMaximum(), expected_3857.xMaximum()),
            (resolved_3857.yMaximum(), expected_3857.yMaximum()),
        ):
            self.assertAlmostEqual(actual, expected, delta=1.0)

        self.assertTrue(mbtiles_path.exists())
        bounds, tile_count = _read_mbtiles_info(mbtiles_path)
        self.assertGreater(tile_count, 0)
        expected_wgs84 = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem(expected_crs),
            QgsCoordinateReferenceSystem("EPSG:4326"),
            project,
        ).transformBoundingBox(expected_rect)
        for actual, expected in (
            (bounds[0], expected_wgs84.xMinimum()),
            (bounds[1], expected_wgs84.yMinimum()),
            (bounds[2], expected_wgs84.xMaximum()),
            (bounds[3], expected_wgs84.yMaximum()),
        ):
            self.assertAlmostEqual(actual, expected, delta=0.05)

    def test_single_layer_basemap_preserves_extent_crs(self):
        cases = (
            ("EPSG:25832", QgsRectangle(560000.0, 5930000.0, 570000.0, 5940000.0)),
            ("EPSG:4326", QgsRectangle(9.9, 53.5, 10.1, 53.6)),
        )
        for idx, (aoi_crs, aoi_rect) in enumerate(cases):
            with self.subTest(aoi_crs=aoi_crs):
                converter, mbtiles = self._make_basemap_converter(
                    f"single_{idx}",
                    "EPSG:25832",
                    "EPSG:3857",
                    aoi_crs,
                    aoi_rect,
                    BaseMapType.SINGLE_LAYER,
                )
                self._run_and_assert_basemap(converter, mbtiles, aoi_crs, aoi_rect)
                QgsProject.instance().clear()

    def test_map_theme_basemap_preserves_extent_crs(self):
        aoi_rect = QgsRectangle(2.25, 48.80, 2.42, 48.90)
        for idx, project_crs in enumerate(("EPSG:2154", "EPSG:3857")):
            with self.subTest(project_crs=project_crs):
                converter, mbtiles = self._make_basemap_converter(
                    f"theme_{idx}",
                    project_crs,
                    "EPSG:2154",
                    "EPSG:4326",
                    aoi_rect,
                    BaseMapType.MAP_THEME,
                )
                self._run_and_assert_basemap(converter, mbtiles, "EPSG:4326", aoi_rect)
                QgsProject.instance().clear()

    def test_export_basemap_as_mbtiles_wraps_unreferenced_extent(self):
        rect = QgsRectangle(560000.0, 5930000.0, 570000.0, 5940000.0)
        cases = (
            ("bare_rect", rect),
            (
                "invalid_crs_ref_rect",
                QgsReferencedRectangle(rect, QgsCoordinateReferenceSystem()),
            ),
        )
        for label, direct_extent in cases:
            with self.subTest(case=label):
                converter, mbtiles = self._make_basemap_converter(
                    label,
                    "EPSG:25832",
                    "EPSG:3857",
                    "EPSG:25832",
                    rect,
                    BaseMapType.SINGLE_LAYER,
                )
                self._run_and_assert_basemap(
                    converter,
                    mbtiles,
                    "EPSG:25832",
                    rect,
                    direct_extent=direct_extent,
                    base_map_type=BaseMapType.SINGLE_LAYER,
                )
                QgsProject.instance().clear()


if __name__ == "__main__":
    unittest.main()
