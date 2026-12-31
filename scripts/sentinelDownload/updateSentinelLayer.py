# /// script
# requires-python = ">=3.13"
# dependencies = [
# "click", "requests", "pystac-client", "rasterio", "pyproj",
# "django-s3-file-field-client==2.0.2",
# "large-image-source-gdal",
# ]
#
# # get GDAL already compiled
# [tool.uv]
# find-links = ["https://girder.github.io/large_image_wheels"]
# ///
from __future__ import annotations

from pathlib import Path

import click
import large_image_source_gdal
from pyproj import Transformer
from pystac_client import Client
import rasterio
from rasterio.windows import Window, from_bounds
import requests
from s3_file_field_client import S3FileFieldClient

STAC_API_URL = "https://earth-search.aws.element84.com/v1"
DOWNLOADS_DIR = Path(__file__).resolve().parent / "downloads"


def get_auth_token(api_root, username, password):
    """Log in with Username and Password to get an authorization token."""
    response = requests.post(
        f"{api_root}/token/",
        json={"username": username, "password": password},
        timeout=30,
    )
    response.raise_for_status()  # stop the script if auth fails
    return response.json()["token"]


def read_cog_window_rgb(cog_url, lon, lat, size_km=10):
    """
    Read a size_km x size_km window from the remote COG at lon, lat.

    Returns 3-band numpy array data (RGB) and updated affine transform.
    """
    with rasterio.open(cog_url) as src:
        # convert lat/lon to image CRS coordinates
        transformer = Transformer.from_crs("EPSG:4326", src.crs, always_xy=True)
        x, y = transformer.transform(lon, lat)

        half_size_m = size_km * 1000 / 2
        bounds = (x - half_size_m, y - half_size_m, x + half_size_m, y + half_size_m)
        click.echo(f"  - Window bounds: {bounds}")
        window = from_bounds(*bounds, transform=src.transform)
        # trim the window to fit the Sentinel tile
        window = window.intersection(Window(0, 0, src.width, src.height))

        # [1, 2, 3] are the red, green and blue color bands
        data = src.read([1, 2, 3], window=window)
        transform = src.window_transform(window)

        # copy the metadata
        meta = src.meta.copy()
        meta.update(
            {"count": 3, "height": data.shape[1], "width": data.shape[2], "transform": transform}
        )
        return data, meta


def find_missing_items(params, existing_dates):
    """Search for Sentinel items, then filter by what's missing."""
    search = Client.open(STAC_API_URL).search(
        collections=["sentinel-2-c1-l2a"],
        intersects={"type": "Point", "coordinates": [params["lon"], params["lat"]]},
        datetime=f"{params['start_date']}/{params['end_date']}",
        query={"eo:cloud_cover": {"lte": params["cloud_cover"]}},
        limit=100,
    )
    missing = {}
    for item in search.items():
        date = item.datetime.date().isoformat()
        if date not in existing_dates and date not in missing:
            missing[date] = item
    return missing


def save_image(item, path, params):
    """Crop image and save it."""
    url = item.assets["visual"].href
    data, profile = read_cog_window_rgb(
        url, params["lon"], params["lat"], size_km=params["size_km"]
    )
    profile["driver"] = "COG"
    with rasterio.open(path, "w", **profile) as file:
        file.write(data)
    click.echo(f"  Saved {path}")


def upload_image(uploader, path):
    """Upload the image to storage."""
    with path.open("rb") as file:
        return uploader.upload_file(
            file_stream=file,
            file_name=path.name,
            file_content_type="image/tiff",
            field_id="core.RasterData.cloud_optimized_geotiff",
        )


def create_raster(session, api_root, dataset, path, uploaded_file):
    """Create a raster in the dataset from an uploaded image."""
    response = session.post(
        f"{api_root}/rasters/",
        json={
            "name": path.name,
            "dataset": dataset["id"],
            "cloud_optimized_geotiff": uploaded_file,
            "metadata": large_image_source_gdal.open(path).getMetadata(),
        },
        timeout=60,
    )
    response.raise_for_status()
    return response.json()


def create_frame(session, api_root, layer, raster, item, index):  # noqa: PLR0913, PLR0917
    """Add a raster to the layer as a frame."""
    date = item.datetime.date().isoformat()
    response = session.post(
        f"{api_root}/layer-frames/",
        json={
            "name": date,
            "layer": layer["id"],
            "raster": raster["id"],
            "index": index,
            "metadata": {"date": date, "item_id": item.id},
        },
        timeout=60,
    )
    response.raise_for_status()


def generate_previews(session, api_root, layer):
    response = session.post(f"{api_root}/layers/{layer['id']}/generate_previews/", timeout=60)
    # in case the endpoint isn't there yet
    if response.status_code == 404:
        click.echo("  Skipped preview generation because the endpoint returned 404")
        return
    response.raise_for_status()
    click.echo("  Requested frame previews")


def get_datasets(session, api_root):
    """Get every dataset."""
    datasets = []
    url = f"{api_root}/datasets/"
    while url:
        response = session.get(url, timeout=30)
        response.raise_for_status()
        page = response.json()
        datasets.extend(page["results"])
        url = page["next"]
    return datasets


def update_dataset(session, api_root, uploader, dataset):
    """Add the missing Sentinel images to the dataset."""
    # get the dataset's layers
    response = session.get(f"{api_root}/datasets/{dataset['id']}/layers/", timeout=30)
    response.raise_for_status()
    layers = response.json()

    # only handle datasets with one layer (not zero or many)
    if len(layers) != 1:
        click.echo(f"  Skipped: expected 1 layer, found {len(layers)}")
        return
    layer = layers[0]
    click.echo(f"  Layer {layer['id']}: {layer['name']}")

    # get the layer's frames
    response = session.get(f"{api_root}/layers/{layer['id']}/frames/", timeout=30)
    response.raise_for_status()
    frames = response.json()

    # get the frame's date
    existing_dates = {(frame["metadata"] or {}).get("date") for frame in frames}
    click.echo(f"  {len(frames)} frames, dates: {existing_dates}")

    # find the dates that need a frame
    params = dataset["metadata"]["params"]
    missing = find_missing_items(params, existing_dates)
    click.echo(f"  {len(missing)} missing dates: {sorted(missing)}")

    # save the image for each missing date, oldest first
    for index, date in enumerate(sorted(missing), start=len(frames)):
        path = DOWNLOADS_DIR / f"sentinel-{date}.tif"
        save_image(missing[date], path, params)
        uploaded_file = upload_image(uploader, path)
        raster = create_raster(session, api_root, dataset, path, uploaded_file)
        create_frame(session, api_root, layer, raster, missing[date], index)
        click.echo(f"  Added frame {index}: {date}")

    # render previews after all the frames have been added
    generate_previews(session, api_root, layer)


@click.command()
@click.option("--api-root", envvar="UVDAT_API_ROOT", required=True)
@click.option("--username", envvar="UVDAT_USERNAME", required=True)
@click.option("--password", envvar="UVDAT_PASSWORD", required=True)
def main(api_root, username, password):
    """Add missing Sentinel images to every dataset marked `auto_sentinel`."""
    DOWNLOADS_DIR.mkdir(exist_ok=True)
    click.echo(f"Using {api_root}")

    # log in
    token = get_auth_token(api_root, username, password)
    click.echo(f"Logged in as {username}")

    # get S3 client
    uploader = S3FileFieldClient(
        f"{api_root}/s3-upload/", headers={"Authorization": f"Token {token}"}
    )

    # start session
    session = requests.Session()

    # set auth token on session headers
    session.headers["Authorization"] = f"Token {token}"

    # GET `/datasets`
    for dataset in get_datasets(session, api_root):
        # filter out datasets that don't have `auto_sentinel`
        metadata = dataset["metadata"] or {}
        if not metadata.get("auto_sentinel"):
            continue
        click.echo(f"{dataset['name']}")
        update_dataset(session, api_root, uploader, dataset)


if __name__ == "__main__":
    main()
