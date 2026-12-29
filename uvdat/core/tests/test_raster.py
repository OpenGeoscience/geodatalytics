from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from django.core.files.base import ContentFile, File
from django.core.files.storage import default_storage
import pytest
from pytest_lazy_fixtures import lf

from uvdat.core.models import RasterData

if TYPE_CHECKING:
    from collections.abc import Callable

SAMPLE_COG = Path(__file__).parent / "data" / "sample_cog.tif"


@pytest.mark.parametrize(
    ("client", "expected_status"),
    [(lf("api_client"), 401), (lf("authenticated_api_client"), 201)],
)
@pytest.mark.django_db
def test_create_raster_data(
    dataset,
    client,
    expected_status,
    s3ff_field_value_factory: Callable[[File[bytes]], str],
):
    with SAMPLE_COG.open("rb") as f:
        key = default_storage.save("sample_cog.tif", File(file=f, name="sample_cog.tif"))
    with default_storage.open(key) as stored:
        s3ff_value = s3ff_field_value_factory(
            stored,
            RasterData._meta.get_field("cloud_optimized_geotiff"),
        )

    expected = {
        "dataset": dataset.id,
        "name": "Sample raster",
        "cloud_optimized_geotiff": s3ff_value,
        "metadata": {"scene": "example"},
    }
    resp = client.post("/api/v1/rasters/", expected, format="json")
    assert resp.status_code == expected_status
    if expected_status == 201:
        data = resp.json()
        assert data["dataset"] == dataset.id
        assert data["name"] == "Sample raster"
        assert "sample_cog" in data["cloud_optimized_geotiff"]
        raster = RasterData.objects.get(id=data["id"])
        assert raster.cloud_optimized_geotiff.size > 0
        assert raster.metadata["bounds"]["srs"]
        assert raster.metadata["scene"] == "example"


@pytest.mark.django_db
def test_create_raster_data_invalid_file(
    dataset,
    authenticated_api_client,
    s3ff_field_value_factory: Callable[[File[bytes]], str],
):
    key = default_storage.save("not_a_raster.tif", ContentFile(b"not a raster"))
    with default_storage.open(key) as stored:
        s3ff_value = s3ff_field_value_factory(
            stored,
            RasterData._meta.get_field("cloud_optimized_geotiff"),
        )

    resp = authenticated_api_client.post(
        "/api/v1/rasters/",
        {"dataset": dataset.id, "cloud_optimized_geotiff": s3ff_value},
        format="json",
    )
    assert resp.status_code == 400
    assert not RasterData.objects.exists()


@pytest.mark.django_db
def test_create_raster_data_no_file(dataset, authenticated_api_client):
    resp = authenticated_api_client.post("/api/v1/rasters/", {"dataset": dataset.id}, format="json")
    assert resp.status_code == 201


@pytest.mark.django_db
def test_create_raster_data_invalid_metadata(dataset, authenticated_api_client):
    resp = authenticated_api_client.post(
        "/api/v1/rasters/",
        {"dataset": dataset.id, "metadata": ["not", "a", "dictionary"]},
        format="json",
    )
    assert resp.status_code == 400
