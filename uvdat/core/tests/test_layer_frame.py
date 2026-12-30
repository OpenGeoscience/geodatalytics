from __future__ import annotations

import pytest
from pytest_lazy_fixtures import lf

from uvdat.core.models import LayerFrame


@pytest.mark.parametrize(
    ("client", "expected_status"),
    [(lf("api_client"), 401), (lf("authenticated_api_client"), 201)],
)
@pytest.mark.django_db
def test_create_layer_frame(layer, raster_data, client, expected_status):
    resp = client.post(
        "/api/v1/layer-frames/",
        {
            "layer": layer.id,
            "raster": raster_data.id,
            "name": "Sample frame",
            "index": 0,
        },
    )
    assert resp.status_code == expected_status
    if expected_status == 201:
        data = resp.json()
        assert data["layer"] == layer.id
        assert data["raster"]["id"] == raster_data.id
        assert data["vector"] is None
        frame = LayerFrame.objects.get(id=data["id"])
        assert frame.raster == raster_data


@pytest.mark.django_db
def test_create_layer_frame_generates_previews(
    layer_frame, raster_data, authenticated_api_client, mocker
):
    delay = mocker.patch("uvdat.core.tasks.frame_preview.generate_frame_previews.delay")
    resp = authenticated_api_client.post(
        "/api/v1/layer-frames/",
        {"layer": layer_frame.layer.id, "raster": raster_data.id, "index": 1},
    )
    assert resp.status_code == 201
    delay.assert_called_once()


@pytest.mark.django_db
def test_create_layer_frame_generates_style_previews(
    layer_frame, layer_style_factory, raster_data, authenticated_api_client, mocker
):
    params = {"palette": "#00ff00"}
    layer_style_factory(layer=layer_frame.layer, raster_style_params=params)
    delay = mocker.patch("uvdat.core.tasks.frame_preview.generate_frame_previews.delay")
    resp = authenticated_api_client.post(
        "/api/v1/layer-frames/",
        {"layer": layer_frame.layer.id, "raster": raster_data.id, "index": 1},
    )
    assert resp.status_code == 201
    assert delay.call_count == 2


@pytest.mark.django_db
def test_create_layer_frame_skips_previews(
    layer, raster_data, vector_data, authenticated_api_client, mocker
):
    delay = mocker.patch("uvdat.core.tasks.frame_preview.generate_frame_previews.delay")
    for data in [{"raster": raster_data.id, "index": 0}, {"vector": vector_data.id, "index": 1}]:
        resp = authenticated_api_client.post("/api/v1/layer-frames/", {"layer": layer.id, **data})
        assert resp.status_code == 201
    delay.assert_not_called()
