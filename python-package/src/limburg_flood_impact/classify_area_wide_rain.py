from pathlib import Path

import numpy as np
from osgeo import gdal, ogr

from ._functions import (
    RASTER_DRIVER,
    TILE_OVERLAP,
    TILE_SIZE,
    VECTOR_DRIVER,
    find_or_create_field,
    flood_mask,
    get_extent,
    get_water_height_array,
    print_progress_bar,
    raster_coordinates,
    set_field_if_higher,
    world_coordinates,
)
from .extent_tile import Extent


def field_name_with_puddles(type: str) -> str:
    return f"max_waterdiepte_gebiedsbreed_incl_kleine_plassen_{type}"


def field_name_without_puddles(type: str) -> str:
    return f"max_waterdiepte_gebiedsbreed_excl_kleine_plassen_{type}"


def _grid(ds):
    return ds.RasterXSize, ds.RasterYSize, ds.GetGeoTransform()


def _periods_by_grid(rasters):
    """Only rasters with the same pixel coordinates can share a tile or building mask."""
    groups = {}
    for period, raster in rasters.items():
        groups.setdefault(_grid(raster), []).append(period)
    return groups.values()


def classify_water_height(
    buildings_layer: ogr.Layer,
    t10_with_puddles: gdal.Dataset,
    t25_with_puddles: gdal.Dataset,
    t100_with_puddles: gdal.Dataset,
    t10: gdal.Dataset,
    t25: gdal.Dataset,
    t100: gdal.Dataset,
    field_name: str = "gebiedsbreed",
    qgis_feedback=None,
):

    with_puddles = {"t10": t10_with_puddles, "t25": t25_with_puddles, "t100": t100_with_puddles}
    without_puddles = {"t10": t10, "t25": t25, "t100": t100}

    for periods in _periods_by_grid(with_puddles):
        masks = {name: (with_puddles[name], without_puddles[name]) for name in periods}
        _classify_grid(buildings_layer, masks, field_name, qgis_feedback)


def _classify_grid(buildings_layer, masks, field_name, qgis_feedback):
    """Rasterize each buffered footprint once per distinct grid, using its own origin and extent."""
    raster = next(iter(masks.values()))[0]
    width, height, gt = _grid(raster)
    inv_gt = gdal.InvGeoTransform(gt)
    classes = {p: find_or_create_field(buildings_layer, f"{field_name}_{p}", ogr.OFTString) for p in masks}
    depths = {p: find_or_create_field(buildings_layer, field_name_with_puddles(p)) for p in masks}
    filtered_depths = {p: find_or_create_field(buildings_layer, field_name_without_puddles(p)) for p in masks}
    bands = {}
    for period, (wet, filtered) in masks.items():
        if _grid(wet) != _grid(filtered):
            raise ValueError(f"Water depth masks for {period} must share a grid")
        bands[period] = wet.GetRasterBand(1), filtered.GetRasterBand(1)

    memory_ds: ogr.DataSource = VECTOR_DRIVER.CreateDataSource("ds")
    memory_layer: ogr.Layer = memory_ds.CreateLayer("geometry_layer", buildings_layer.GetSpatialRef(), ogr.wkbPolygon)

    raster_bbox = get_extent(raster)

    buildings_layer.SetSpatialFilter(raster_bbox)

    feature: ogr.Feature
    for feature in buildings_layer:
        if qgis_feedback is not None and qgis_feedback.isCanceled():
            break

        geometry = feature.GetGeometryRef()
        if geometry is None or geometry.IsEmpty():
            continue
        geom = geometry.Buffer(1)

        if not raster_bbox.Intersect(geom):
            continue

        if not geom.Within(raster_bbox):
            geom = geom.Intersection(raster_bbox)

        minX, maxX, minY, maxY = geom.GetEnvelope()

        rMinX, rMinY = raster_coordinates(minX, maxY, inv_gt)
        last_col, last_row = raster_coordinates(maxX, minY, inv_gt)

        # Let ALL_TOUCHED decide which boundary pixels count, including
        # footprints on exact pixel lines. ReadAsArray uses exclusive ends.
        rMinX, rMinY = max(0, rMinX), max(0, rMinY)
        rMaxX, rMaxY = min(width, last_col + 1), min(height, last_row + 1)
        if rMinX >= rMaxX or rMinY >= rMaxY:
            continue

        new_feature = ogr.Feature(memory_layer.GetLayerDefn())
        new_feature.SetGeometry(geom)
        memory_layer.CreateFeature(new_feature)
        feature_raster_ds: gdal.Dataset = RASTER_DRIVER.Create(
            "geom_raster",
            int(rMaxX - rMinX),
            int(rMaxY - rMinY),
            bands=1,
            eType=gdal.GDT_Float64,
        )
        t_coords = world_coordinates(rMinX, rMinY, gt)
        feature_raster_ds.SetGeoTransform([t_coords[0], gt[1], gt[2], t_coords[1], gt[4], gt[5]])
        feature_raster_ds.SetProjection(raster.GetProjection())

        gdal.RasterizeLayer(
            feature_raster_ds,
            [1],
            memory_layer,
            burn_values=[1],
            options=["ALL_TOUCHED=TRUE"],
        )

        memory_layer.DeleteFeature(new_feature.GetFID())
        feature_rasterized = feature_raster_ds.GetRasterBand(1).ReadAsArray()

        for period, (wet, filtered) in bands.items():
            water = get_water_height_array(wet, rMinX, rMaxX, rMinY, rMaxY)
            water_filtered = get_water_height_array(filtered, rMinX, rMaxX, rMinY, rMaxY)
            changed = set_field_if_higher(feature, depths[period], float(np.max(water * feature_rasterized)))
            filtered_changed = set_field_if_higher(
                feature, filtered_depths[period], float(np.max(water_filtered * feature_rasterized))
            )
            if changed or filtered_changed:
                # Keep the maxima from all tiles when a building crosses a tile boundary.
                feature.SetField(
                    classes[period],
                    column_value(
                        feature.GetFieldAsDouble(depths[period]), feature.GetFieldAsDouble(filtered_depths[period])
                    ),
                )

        feature_set = buildings_layer.SetFeature(feature)
        if feature_set != 0:
            raise RuntimeError(f"Error while inserting Feature: {gdal.GetLastErrorMsg()}, {gdal.GetLastErrorNo()}")

    buildings_layer.SetSpatialFilter(None)

    memory_layer = None
    memory_ds = None


def column_value(value_with_puddles: float, value_without_puddles: float) -> str:
    if 0.15 < value_with_puddles and value_without_puddles <= 0.15:
        return "Risico, lokale herkomst"
    elif 0.15 < value_without_puddles:
        return "Risico, regionale herkomst"
    elif value_with_puddles <= 0.15:
        return "Geen risico"

    return "Geen risico"


def classify_area_wide_rain(buildings_path: Path, t10: Path, t25: Path, t100: Path, qgis_feedback=None):
    gdal.UseExceptions()

    buildings_ds: ogr.DataSource = ogr.Open(buildings_path.as_posix(), True)
    tmp_building_layer: ogr.Layer = buildings_ds.GetLayer()

    source_mem: ogr.DataSource = VECTOR_DRIVER.CreateDataSource("memData")
    buildings_layer: ogr.Layer = source_mem.CopyLayer(
        tmp_building_layer, tmp_building_layer.GetName(), ["OVERWRITE=YES"]
    )

    tmp_building_layer = None

    rasters = {"t10": gdal.Open(t10.as_posix()), "t25": gdal.Open(t25.as_posix()), "t100": gdal.Open(t100.as_posix())}
    # Tile each coverage independently. A window from T10 may fall completely
    # outside T25 or T100, even when all three have the same pixel size.
    jobs = [
        (tile, periods)
        for periods in _periods_by_grid(rasters)
        for tile in Extent.from_gdal_ds(rasters[periods[0]]).create_tiles(TILE_SIZE)
    ]
    for i, (tile, periods) in enumerate(jobs, start=1):
        buildings_layer.ResetReading()
        if qgis_feedback is None:
            print_progress_bar(i, len(jobs), "Tiles processed.")

        tile.buffer_by(TILE_OVERLAP)
        masks = {}
        for period in periods:
            if qgis_feedback is not None and qgis_feedback.isCanceled():
                return
            part = tile.extract_from(rasters[period])
            wet = flood_mask(part, only_water_height_above=0.02)
            if qgis_feedback is not None and qgis_feedback.isCanceled():
                return
            filtered = flood_mask(part, only_water_height_above=0.02, minimal_area_of_water_pond=200)
            masks[period] = wet, filtered

        _classify_grid(buildings_layer, masks, "gebiedsbreed", qgis_feedback)
        if qgis_feedback is not None:
            if qgis_feedback.isCanceled():
                return
            qgis_feedback.setProgress((i / len(jobs)) * 100)

    buildings_ds.CopyLayer(buildings_layer, buildings_layer.GetName(), ["OVERWRITE=YES"])

    buildings_layer = None
    buildings_ds = None


if __name__ == "__main__":
    classify_area_wide_rain(
        Path("/home/cahik/Lutra/Floods/New_Data/Overig benodigde data/BAG_panden.gpkg"),
        Path("/home/cahik/Lutra/Floods/New_Data/rasters/T10Compleet.tif"),
        Path("/home/cahik/Lutra/Floods/New_Data/rasters/T25Compleet.tif"),
        Path("/home/cahik/Lutra/Floods/New_Data/rasters/T100Compleet.tif"),
    )
