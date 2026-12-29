from __future__ import annotations

import json

from django.contrib.gis.db.models import Extent
from django.db import connection, transaction
from django.http import HttpResponse
from django_large_image import utilities
from django_large_image.rest import LargeImageVSIFileDetailMixin
import large_image
import numpy as np
from rest_framework import mixins
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from uvdat.core.models import RasterData, VectorData, VectorFeature
from uvdat.core.rest.serializers import RasterDataSerializer, VectorDataSerializer
from uvdat.core.tasks.data import create_vector_features

VECTOR_TILE_SQL = """
WITH
tilenv as (
    SELECT ST_TRANSFORM(ST_TileEnvelope(%(z)s, %(x)s, %(y)s), %(srid)s) as te
),
tilenvbounds as (
    SELECT
        ST_XMin(te) as xmin,
        ST_YMin(te) as ymin,
        ST_XMax(te) as xmax,
        ST_YMax(te) as ymax,
        (ST_XMax(te) - ST_XMin(te)) / 4 as segsize
    FROM tilenv
),
env as (
    SELECT ST_Segmentize(
        ST_MakeEnvelope(
            xmin,
            ymin,
            xmax,
            ymax,
            %(srid)s
        ),
        segsize
    ) as seg
    FROM tilenvbounds
),
bounds as (
    SELECT
        seg as geom,
        seg::box2d as b2d
    FROM env
),
mvtgeom as (
    SELECT
        ST_AsMVTGeom(
            ST_Transform(t.geometry, %(srid)s),
            bounds.b2d
        ) AS geom,
    t.properties as properties
    FROM
        core_vectorfeature t,
        bounds
    WHERE
        t.vector_data_id = %(vector_data_id)s
        AND ST_Intersects(
            ST_Transform(t.geometry, %(srid)s),
            ST_Transform(bounds.geom, %(srid)s)
        )
        REPLACE_WITH_FILTERS
)
SELECT ST_AsMVT(mvtgeom.*) FROM mvtgeom
;
"""


def get_filter_string(filters: dict | None = None):
    if filters is None:
        return ""

    return_str = ""
    for key, value in filters.items():
        key_path = key.replace(".", ",")
        return_str += f" AND t.properties #>> '{{{key_path}}}' = '{value}'"
    return return_str


class RasterDataViewSet(
    GenericViewSet, mixins.CreateModelMixin, mixins.RetrieveModelMixin, LargeImageVSIFileDetailMixin
):
    queryset = RasterData.objects.select_related("dataset").all()
    serializer_class = RasterDataSerializer
    FILE_FIELD_NAME = "cloud_optimized_geotiff"
    # Prefer /vsis3/bucket/key over presigned HTTP URLs for GDAL VSI access.
    USE_PRESIGNED_URLS = False

    # when creating a new raster get its metadata via `large_image`
    @transaction.atomic  # avoid partial save of raster data in database
    def perform_create(self, serializer):
        raster = serializer.save()
        # skip metadata if there's no file
        if not raster.cloud_optimized_geotiff:
            return
        # get a local copy of the file
        # this requires the raster to be saved first
        path = utilities.field_file_to_local_path(raster.cloud_optimized_geotiff)
        # get file metadata by reading it with `large_image`
        metadata = raster.metadata or {}
        try:
            source = large_image.open(path)
        except large_image.exceptions.TileSourceError as error:
            raise ValidationError({"cloud_optimized_geotiff": "Not a raster file"}) from error
        metadata.update(source.getMetadata())

        raster.metadata = metadata

        # save the raster again, now with the metadata
        raster.save()

    @action(detail=True, methods=["get"])
    def pixel(self, request, **kwargs):
        source = self.get_tile_source(request)
        pixel = source.getPixel(
            region={
                "units": "EPSG:4326",
                "right": request.query_params.get("lng"),
                "top": request.query_params.get("lat"),
            }
        )
        value = np.array(pixel.get("value")).astype(source.dtype)[: source.bandCount].tolist()
        return HttpResponse(
            json.dumps(value),
            status=200,
        )


class VectorDataViewSet(GenericViewSet, mixins.CreateModelMixin, mixins.RetrieveModelMixin):
    queryset = VectorData.objects.select_related("dataset").all()
    serializer_class = VectorDataSerializer

    def perform_create(self, serializer):
        vector_data = serializer.save()
        create_vector_features(vector_data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = VectorDataSerializer(instance)
        return Response(serializer.data)

    @action(detail=True, methods=["get"])
    def bounds(self, request, **kwargs):
        instance = self.get_object()
        features = VectorFeature.objects.filter(vector_data=instance)
        extent = features.aggregate(Extent("geometry")).get("geometry__extent")
        return Response(extent, status=200)

    @action(detail=True, methods=["get"])
    def summary(self, request, **kwargs):
        instance = self.get_object()
        return Response(instance.get_summary(), status=200)

    @action(
        detail=True,
        methods=["get"],
        url_path=r"tiles/(?P<z>\d+)/(?P<x>\d+)/(?P<y>\d+)",
        url_name="tiles",
    )
    def get_vector_tile(self, request, pk: str, x: str, y: str, z: str):
        filters = request.query_params.copy()
        filters.pop("token", None)
        filters_string = get_filter_string(filters)
        with connection.cursor() as cursor:
            cursor.execute(
                VECTOR_TILE_SQL.replace("REPLACE_WITH_FILTERS", filters_string),
                {
                    "z": z,
                    "x": x,
                    "y": y,
                    "srid": 3857,
                    "vector_data_id": pk,
                },
            )
            row = cursor.fetchone()

        tile = row[0]
        return HttpResponse(
            tile,
            content_type="application/octet-stream",
            status=200 if tile else 204,
        )
