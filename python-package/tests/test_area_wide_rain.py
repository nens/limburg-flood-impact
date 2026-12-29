"""Regression tests for area-wide rainfall at raster edges (issue #16)."""
import tempfile
import unittest
from pathlib import Path

import numpy as np
from osgeo import gdal, ogr, osr

from limburg_flood_impact._functions import VECTOR_DRIVER, geom_from_limits
from limburg_flood_impact.classify_area_wide_rain import (
    classify_area_wide_rain,
    classify_water_height,
    field_name_with_puddles,
    field_name_without_puddles,
)

X, Y = 186000, 360000


class AreaWideRainTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        gdal.UseExceptions()
        cls.srs = osr.SpatialReference()
        cls.srs.ImportFromEPSG(28992)

    @classmethod
    def tearDownClass(cls):
        cls.srs = None

    def raster(self, width=12, height=12, left=0, top=0, path=None):
        driver = gdal.GetDriverByName("GTiff" if path else "MEM")
        ds = driver.Create(str(path or ""), width, height, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((X + left, 1, 0, Y - top, 0, -1))
        ds.SetProjection(self.srs.ExportToWkt())
        band = ds.GetRasterBand(1)
        band.Fill(0)
        band.SetNoDataValue(-9999)
        return ds

    def buildings(self, *boxes, path=None):
        driver = ogr.GetDriverByName("GPKG") if path else VECTOR_DRIVER
        ds = driver.CreateDataSource(str(path or ""))
        layer = ds.CreateLayer("buildings", self.srs, ogr.wkbPolygon)
        for left, top, right, bottom in boxes:
            feature = ogr.Feature(layer.GetLayerDefn())
            geometry = geom_from_limits(X + left, X + right, Y - bottom, Y - top)
            geometry.FlattenTo2D()
            feature.SetGeometry(geometry)
            layer.CreateFeature(feature)
        return ds

    def test_shorter_t100_at_reported_window(self):
        # Buffering by one metre gives (783, 867), 11 x 29 on the T10 grid.
        ds = self.buildings((784.25, 868.25, 792.30, 894.70))
        t10 = self.raster(800, 1100)
        t100 = self.raster(793, 1100)
        t100.GetRasterBand(1).WriteArray(np.array([[0.5]]), 792, 877)
        classify_water_height(ds.GetLayer(), t10, t10, t100, t10, t10, t100)
        row = next(iter(ds.GetLayer()))
        self.assertEqual(row[field_name_with_puddles("t100")], 0.5)
        self.assertEqual(row["gebiedsbreed_t100"], "Risico, regionale herkomst")

    def test_right_and_bottom_cells_are_included(self):
        ds = self.buildings((11.5, 4, 15, 5), (4, 11.5, 5, 15), (11.5, 11.5, 13, 13))
        wet, dry = self.raster(), self.raster()
        for x, y, value in [(11, 4, 0.25), (4, 11, 0.5), (11, 11, 0.75)]:
            wet.GetRasterBand(1).WriteArray(np.array([[value]]), x, y)
        classify_water_height(ds.GetLayer(), wet, wet, wet, dry, dry, dry)
        rows = list(ds.GetLayer())
        self.assertEqual([f[field_name_with_puddles("t10")] for f in rows], [0.25, 0.5, 0.75])
        for row in rows:
            self.assertEqual(row[field_name_without_puddles("t10")], 0.0)
            self.assertEqual(row["gebiedsbreed_t10"], "Risico, lokale herkomst")

    def test_shifted_origins_and_uncovered_buildings(self):
        ds = self.buildings((6, 6, 7, 7), (14, 14, 15, 15), (25, 25, 26, 26))
        first = self.raster()
        shifted = self.raster(left=4, top=4)
        shifted.GetRasterBand(1).WriteArray(np.array([[0.25]]), 2, 2)
        shifted.GetRasterBand(1).WriteArray(np.array([[0.75]]), 6, 6)
        classify_water_height(ds.GetLayer(), first, first, shifted, first, first, shifted)
        rows = list(ds.GetLayer())
        self.assertEqual(rows[0][field_name_with_puddles("t100")], 0.25)
        self.assertIsNone(rows[1]["gebiedsbreed_t10"])
        self.assertEqual(rows[1]["gebiedsbreed_t100"], "Geen risico")
        self.assertIsNone(rows[2]["gebiedsbreed_t100"])

    def test_inside_and_outside_single_cell_raster(self):
        ds = self.buildings((-1, -1, 0.5, 0.5), (2, 2, 4, 4))
        wet = self.raster(1, 1)
        wet.GetRasterBand(1).Fill(0.5)
        classify_water_height(ds.GetLayer(), wet, wet, wet, wet, wet, wet)
        rows = list(ds.GetLayer())
        self.assertEqual(rows[0][field_name_with_puddles("t25")], 0.5)
        self.assertIsNone(rows[1][field_name_with_puddles("t25")])

    def test_exact_pixel_boundary_uses_all_touched(self):
        ds = self.buildings((4, 2, 5, 7))
        wet = self.raster()
        # A corner of the buffer touches column 6. Rounding 6.5 to 6
        # before creating the window cuts off this column.
        wet.GetRasterBand(1).WriteArray(np.array([[0.5]]), 6, 1)
        classify_water_height(ds.GetLayer(), wet, wet, wet, wet, wet, wet)
        self.assertEqual(next(iter(ds.GetLayer()))[field_name_with_puddles("t10")], 0.5)

    def test_map_extending_across_tiles_combines_maxima(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.gpkg"
            self.buildings((900, 4, 1090, 18), path=path)
            rasters = [Path(folder) / f"depth_{name}.tif" for name in ("t10", "t25", "t100")]
            for i, file in enumerate(rasters):
                ds = self.raster(1120, 25, path=file)
                band = ds.GetRasterBand(1)
                band.WriteArray(np.full((3, 3), 0.5, dtype=np.float32), 910, 6)
                if i:
                    band.WriteArray(np.full((20, 20), 0.25, dtype=np.float32), 1060, 0)
                band = ds = None
            classify_area_wide_rain(path, *rasters)
            ds = ogr.Open(str(path))
            row = next(iter(ds.GetLayer()))
            self.assertEqual(row["gebiedsbreed_t10"], "Risico, lokale herkomst")
            self.assertEqual(row["gebiedsbreed_t25"], "Risico, regionale herkomst")
            self.assertEqual(row[field_name_with_puddles("t25")], 0.5)
            self.assertEqual(row[field_name_without_puddles("t25")], 0.25)
            row = ds = None

    def test_classify_files_with_different_coverage(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.gpkg"
            self.buildings((1, 1, 3, 3), (1501, 1, 1503, 3), path=path)
            rasters = [Path(folder) / f"depth_{name}.tif" for name in ("t10", "t25", "t100")]
            for file, left in zip(rasters, (0, 0, 1500)):
                ds = self.raster(20, 20, left=left, path=file)
                ds.GetRasterBand(1).Fill(0.25)
                ds = None
            classify_area_wide_rain(path, *rasters)
            ds = ogr.Open(str(path))
            rows = list(ds.GetLayer())
            self.assertEqual(rows[0]["gebiedsbreed_t10"], "Risico, regionale herkomst")
            self.assertIsNone(rows[0]["gebiedsbreed_t100"])
            self.assertIsNone(rows[1]["gebiedsbreed_t25"])
            self.assertEqual(rows[1]["gebiedsbreed_t100"], "Risico, regionale herkomst")
            rows = ds = None
