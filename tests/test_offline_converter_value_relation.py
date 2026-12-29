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
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsEditorWidgetSetup,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas
from qgis.PyQt.QtCore import QCoreApplication, QEvent, QMetaType
from qgis.testing import start_app

from libqfieldsync.layer import SyncAction
from libqfieldsync.offline_converter import LayerData, OfflineConverter
from libqfieldsync.offliners import BaseOffliner, PythonMiniOffliner, QgisCoreOffliner

# Cleaning up the application is turned off to avoid segfaults upon exiting tests
start_app(cleanup=False)

AOI_WKT = "POLYGON((1 47, 3 47, 3 49, 1 49, 1 47))"
OBS_URI = "Point?crs=EPSG:4326&field=item_code:integer"
LOOKUP_URI = "None?field=code:integer&field=label:string"


def _write_gpkg(path: Path, name: str, uri: str, attrs: list[object], geom: Any = None):
    mem = QgsVectorLayer(uri, name, "memory")
    feat = QgsFeature(mem.fields())
    feat.setAttributes(attrs)
    if geom is not None:
        feat.setGeometry(geom)

    mem.dataProvider().addFeature(feat)
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = "GPKG"
    opts.layerName = name
    ctx = QgsProject.instance().transformContext()
    QgsVectorFileWriter.writeAsVectorFormatV3(mem, str(path), ctx, opts)
    return f"{path}|layername={name}"


def _layer_data(layer: QgsVectorLayer, lid: str = "", src: str = "") -> LayerData:
    return {
        "id": lid or layer.id(),
        "name": layer.name(),
        "type": layer.type(),
        "source": src or layer.source(),
        "fields": layer.fields(),
    }


def _vr_cfg(lid: str, target: Optional[QgsVectorLayer] = None) -> dict[str, Any]:
    cfg: dict[str, Any] = {"Group": "prio_winter", "Key": "code", "Layer": lid}
    cfg["Value"] = "label"
    if target is not None:
        cfg["LayerName"] = target.name()
        cfg["LayerProviderName"] = target.providerType()
        cfg["LayerSource"] = target.source()

    return cfg


class OfflineConverterValueRelationTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        QgsProject.instance().clear()
        for widget in QgsApplication.allWidgets():
            if isinstance(widget, QgsMapCanvas):
                widget.waitWhileRendering()

        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def setUp(self):
        QgsProject.instance().clear()
        self.source_dir = Path(tempfile.mkdtemp())
        self.target_dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        QgsProject.instance().clear()
        gc.collect()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        shutil.rmtree(self.source_dir, ignore_errors=True)
        shutil.rmtree(self.target_dir, ignore_errors=True)

    def _make_converter(
        self,
        project: QgsProject,
        path: Optional[Path] = None,
        offliner: Optional[BaseOffliner] = None,
        data: Optional[dict[str, LayerData]] = None,
    ) -> tuple[OfflineConverter, list[tuple[str, str]]]:
        out = str(path or self.target_dir.joinpath("project_qfield.qgs"))
        conv = OfflineConverter(
            project, out, AOI_WKT, "EPSG:4326", [], offliner or PythonMiniOffliner()
        )
        if data is not None:
            conv._OfflineConverter__layer_data_by_id = data

        warnings: list[tuple[str, str]] = []
        conv.warning.connect(lambda title, msg: warnings.append((title, msg)))
        return conv, warnings

    def _post_process(
        self,
        layers: tuple[QgsVectorLayer, ...],
        cfg: dict[str, Any],
        data: dict[str, LayerData],
        raw_field: bool = False,
    ) -> tuple[dict[str, Any], list[tuple[str, str]]]:
        proj = QgsProject.instance()
        proj.clear()
        proj.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        obs = QgsVectorLayer(OBS_URI, "observations", "memory")
        for layer in (*layers, obs):
            proj.addMapLayer(layer)

        idx = obs.fields().indexOf("item_code")
        if raw_field:
            ews = SimpleNamespace(type=lambda: "ValueRelation", config=lambda: cfg)
            fld: Any = SimpleNamespace(
                name=lambda: "item_code", editorWidgetSetup=lambda: ews
            )
        else:
            obs.setEditorWidgetSetup(idx, QgsEditorWidgetSetup("ValueRelation", cfg))
            fld = obs.fields().field("item_code")

        conv, warnings = self._make_converter(proj, data=data)
        conv.post_process_value_relation_fields(obs, fld)
        return obs.editorWidgetSetup(idx).config(), warnings

    def _export_shared_source(
        self, prefix: str, target_action: str, offliner_cls: type[BaseOffliner]
    ) -> tuple[QgsProject, dict[str, Any], str, list[tuple[str, str]]]:
        wd = self.source_dir.joinpath(prefix)
        wd.mkdir(parents=True, exist_ok=True)
        src = _write_gpkg(wd.joinpath("lookup.gpkg"), "items", LOOKUP_URI, [1, "Alpha"])
        pt = QgsGeometry.fromPointXY(QgsPointXY(2.0, 48.0))
        obs_src = _write_gpkg(wd.joinpath("obs.gpkg"), "observations", OBS_URI, [1], pt)

        proj = QgsProject.instance()
        proj.clear()
        proj.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        other = QgsVectorLayer(src, "a_lookup_plain", "ogr")
        target = QgsVectorLayer(src, "z_lookup_grouped", "ogr")
        obs = QgsVectorLayer(obs_src, "observations", "ogr")
        self.assertTrue(other.isValid() and target.isValid() and obs.isValid())
        self.assertLess(other.id(), target.id())

        fld = QgsField("prio_winter", QMetaType.Type.QString)
        target.addExpressionField("'winter'", fld)
        self.assertGreaterEqual(target.fields().indexOf("prio_winter"), 0)
        self.assertEqual(other.fields().indexOf("prio_winter"), -1)

        other.setCustomProperty("QFieldSync/action", SyncAction.OFFLINE)
        target.setCustomProperty("QFieldSync/action", target_action)
        obs.setCustomProperty("QFieldSync/action", SyncAction.OFFLINE)
        vr = QgsEditorWidgetSetup("ValueRelation", _vr_cfg(target.id(), target))
        obs.setEditorWidgetSetup(obs.fields().indexOf("item_code"), vr)

        orig_id = target.id()
        for layer in (other, target, obs):
            proj.addMapLayer(layer)

        self.assertTrue(proj.write(str(wd.joinpath("project.qgs"))))
        out = self.target_dir.joinpath(prefix, "project_qfield.qgs")
        conv, warnings = self._make_converter(proj, out, offliner_cls())
        conv.convert()

        exported = QgsProject.instance()
        exported.clear()
        self.assertTrue(exported.read(str(out)))
        exp_obs = exported.mapLayersByName("observations")[0]
        ews = exp_obs.editorWidgetSetup(exp_obs.fields().indexOf("item_code"))
        self.assertEqual(ews.type(), "ValueRelation")
        return exported, ews.config(), orig_id, warnings

    def test_same_source_export_preserves_target_and_group(self):
        cases = (
            ("both_offline", SyncAction.OFFLINE, False),
            ("mixed_copy", SyncAction.COPY, True),
        )
        for prefix, action, same_id in cases:
            for cls in (QgisCoreOffliner, PythonMiniOffliner):
                with self.subTest(case=prefix, offliner=cls.__name__):
                    tag = f"{prefix}_{cls.__name__}"
                    proj, cfg, oid, warns = self._export_shared_source(tag, action, cls)
                    self.assertEqual(warns, [])
                    self.assertEqual(cfg["Group"], "prio_winter")
                    if same_id:
                        self.assertEqual(cfg["Layer"], oid)

                    ref = proj.mapLayer(cfg["Layer"])
                    self.assertIsNotNone(ref)
                    self.assertEqual(ref.name(), "z_lookup_grouped")
                    self.assertGreaterEqual(ref.fields().indexOf("prio_winter"), 0)
                    proj.clear()

    def test_removed_target_warns_and_does_not_hijack_shared_source_layer(self):
        for cls in (QgisCoreOffliner, PythonMiniOffliner):
            with self.subTest(offliner=cls.__name__):
                tag = f"removed_{cls.__name__}"
                rm = SyncAction.REMOVE
                proj, cfg, oid, warns = self._export_shared_source(tag, rm, cls)
                self.assertEqual(len(warns), 1)
                self.assertEqual(proj.mapLayersByName("z_lookup_grouped"), [])
                other = proj.mapLayersByName("a_lookup_plain")[0]
                self.assertIn("lookup.gpkg", str(other.customProperty("remoteSource")))
                self.assertNotEqual(other.customProperty("remoteLayerId"), oid)
                self.assertEqual(cfg["Layer"], oid)
                self.assertNotEqual(cfg["Layer"], other.id())
                self.assertIsNone(proj.mapLayer(cfg["Layer"]))
                proj.clear()

    def test_missing_or_none_layer_key_emits_warning_without_key_error(self):
        cases = (
            ("missing_key", {"Key": "code", "Value": "label"}),
            ("none_value", {"Key": "code", "Layer": None, "Value": "label"}),
        )
        for label, cfg in cases:
            with self.subTest(case=label):
                _, warns = self._post_process((), cfg, {}, raw_field=True)
                self.assertEqual(len(warns), 1)

    def test_fallback_matches_remote_source_and_name_when_ids_changed(self):
        other = QgsVectorLayer(LOOKUP_URI, "a_lookup_plain", "memory")
        target = QgsVectorLayer(LOOKUP_URI, "z_lookup_grouped", "memory")
        self.assertLess(other.id(), target.id())
        src = "/data/lookup.gpkg|layername=items"
        other.setCustomProperty("remoteSource", src)
        target.setCustomProperty("remoteSource", src)
        oid = "old_target_id_1234"
        data = {oid: _layer_data(target, oid, src)}
        cfg, warns = self._post_process((other, target), _vr_cfg(oid), data)
        self.assertEqual(warns, [])
        self.assertEqual(cfg["Layer"], target.id())
        self.assertEqual(cfg["Group"], "prio_winter")

    def test_post_process_value_relation_does_not_mutate_original_config(self):
        target = QgsVectorLayer(LOOKUP_URI, "z_lookup_grouped", "memory")
        target.setCustomProperty("QFieldSync/remoteLayerId", "old_target_id")
        orig_cfg = _vr_cfg("old_target_id")
        data = {"old_target_id": _layer_data(target, "old_target_id")}
        cfg, warns = self._post_process((target,), orig_cfg, data, raw_field=True)
        self.assertEqual(warns, [])
        self.assertEqual(orig_cfg["Layer"], "old_target_id")
        self.assertEqual(cfg["Layer"], target.id())
        self.assertEqual(cfg["Group"], "prio_winter")

    def test_resolve_layer_uses_qfieldsync_remote_layer_id_for_copied_layer(self):
        copied = QgsVectorLayer(LOOKUP_URI, "z_lookup_copy", "memory")
        oid = "orig_copied_id"
        self.assertNotEqual(oid, copied.id())
        copied.setCustomProperty("QFieldSync/remoteLayerId", oid)
        vr = _vr_cfg("stale_layer_id", copied)
        cfg, warns = self._post_process((copied,), vr, {oid: _layer_data(copied, oid)})
        self.assertEqual(warns, [])
        self.assertEqual(cfg["Layer"], copied.id())
        self.assertEqual(cfg["Group"], "prio_winter")


if __name__ == "__main__":
    unittest.main()
