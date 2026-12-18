"""Forward caller access to the central catalogue and Datalab exports."""

import datetime
import json
from copy import deepcopy
from functools import partial, wraps
from urllib.parse import urljoin, urlsplit

import attr
import pystac
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from openeo_pg_parser_networkx.process_registry import Process
from pystac.extensions.projection import ProjectionExtension
from pystac_client import Client
from pystac_client.stac_api_io import StacApiIO
from rio_tiler.constants import WGS84_CRS
from rio_tiler.tasks import create_tasks
from starlette.responses import JSONResponse
from titiler.openeo import main
from titiler.openeo.errors import AuthenticationRequired
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.formats import get_input_format
from titiler.openeo.reader import OpenEOReader, SimpleSTACReader, _item_looks_like_sar, _reader
from titiler.openeo.stacapi import LoadCollection, LoadStac, cache_config, stacApiBackend

from export_access import (
    CALLER, CallerMiddleware, DirectCOGReader, DirectRaster, WorkspaceEnv, access_policy,
    asset_options, catalogue_text, url_origin,
)


STAC_URL = str(main.backend_settings.stac_api_url).rstrip("/")
ORIGINAL_REQUEST = StacApiIO.request


def catalogue_request(self, href, method=None, headers=None, parameters=None):
    if (body := catalogue_text(href, STAC_URL, method, headers, parameters)) is not None:
        return body
    return ORIGINAL_REQUEST(self, href, method=method, headers=headers, parameters=parameters)


class CallerClient(Client):
    def get_collection(self, collection_id):
        # PySTAC has a separate LRU cache that does not include the caller.
        return Client.get_collection.__wrapped__(self, collection_id)


class CallerBackend(stacApiBackend):
    @property
    def client(self):
        if self._client_cache is None:
            self._client_cache = CallerClient.open(self.url, stac_io=StacApiIO())
        return self._client_cache


class DirectOpenEOReader(DirectRaster, OpenEOReader):
    pass


@attr.s
class ExportReader(SimpleSTACReader):
    token = attr.ib(default="", repr=False)
    ctx = attr.ib(default=WorkspaceEnv)
    reader = attr.ib(default=DirectOpenEOReader)

    def __attrs_post_init__(self):
        # SAR projection checks can open asset headers before a pixel read.
        if _item_looks_like_sar(self.input):
            for name, metadata in self.input.assets.items():
                asset_options(self.input, name, {
                    "name": name, "url": metadata.get_absolute_href() or metadata.href,
                }, self.token)
        super().__attrs_post_init__()

    def _get_asset_info(self, asset):
        return asset_options(self.input, asset, super()._get_asset_info(asset), self.token)


class ExportLoadStac(LoadStac):
    def _load_stac_object(self, url):
        if urlsplit(url).scheme not in {"http", "https"}:
            raise HTTPException(400, "STAC input requires an HTTP URL")
        if (body := catalogue_text(url, STAC_URL)) is not None:
            return pystac.read_dict(json.loads(body), href=url)
        return super()._load_stac_object(url)


def caller_loader(original, loader):
    @wraps(original)
    def execute(*args, **kwargs):
        # Bind the token before rio-tiler starts its own asset-reading threads.
        return loader(partial(ExportReader, token=CALLER.get()))(*args, **kwargs)
    return execute


def url_asset(url, options):
    """Resolve the selected asset against the configured STAC catalogue."""
    metadata_url, name = options.get("stac_item"), options.get("asset")
    if metadata_url is None and name is None:
        if url_origin(url) in {url_origin(value) for value in access_policy()["s3Origins"]}:
            raise HTTPException(400, "Use load_stac or provide options.stac_item and options.asset")
        return None, None
    if not isinstance(metadata_url, str) or not metadata_url or not isinstance(name, str):
        raise HTTPException(400, "Select an item from the configured STAC catalogue and its asset")
    metadata_url = urljoin(STAC_URL + "/", metadata_url)
    body = catalogue_text(metadata_url, STAC_URL)
    if body is None:
        raise HTTPException(400, "Select an item from the configured STAC catalogue and its asset")
    try:
        item = pystac.read_dict(json.loads(body), href=metadata_url)
        if not isinstance(item, pystac.Item):
            raise ValueError
        asset = item.assets[name]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "The STAC item or selected asset is invalid") from None
    addresses = [asset.get_absolute_href() or asset.href, *(value.get("href") for value in asset.extra_fields.get("alternate", {}).values()
                               if isinstance(value, dict))]
    if url not in addresses:
        raise HTTPException(400, "The input URL differs from the selected STAC asset")
    return item, asset


def private_load_url(original):
    @wraps(original)
    def load_url(url, format=None, options=None):
        url_origin(url)
        options = options or {}
        if not isinstance(options, dict):
            raise HTTPException(400, "load_url options must be an object")
        source, source_asset = url_asset(url, options)
        input_format = get_input_format(format) if format else None
        if source is None and input_format is not None and input_format.reader is not None:
            return original(url, format=format, options=options)
        if source is not None and format and format.lower() not in {"gtiff", "geotiff", "cog", "tiff"}:
            raise HTTPException(400, "Private export URLs support raster input only")
        token = CALLER.get()
        info = asset_options(source, options["asset"], {"name": options["asset"], "url": url}, token) if source else {"url": url}
        href, environment = info["url"], info.get("env", {})
        with WorkspaceEnv(**environment), DirectCOGReader(href) as cog:
            width, height, crs = cog.dataset.width, cog.dataset.height, cog.dataset.crs
            bounds = tuple(float(value) for value in cog.bounds)
            geographic = list(cog.get_geographic_bounds(WGS84_CRS))
            transform = list(cog.dataset.transform)[:6]
        west, south, east, north = geographic
        acquisition = source.datetime if source else None
        timestamp = acquisition or datetime.datetime.now(datetime.timezone.utc)
        item = pystac.Item(
            id="cog", bbox=geographic,
            geometry={"type": "Polygon", "coordinates": [[
                [west, south], [east, south], [east, north], [west, north], [west, south],
            ]]}, datetime=timestamp, collection=source.collection_id if source else None,
            properties=deepcopy(source.properties) if source else {},
        )
        if source:
            item.extra_fields.update(deepcopy(source.extra_fields))
        item.add_asset("data", pystac.Asset(
            href=(source_asset.get_absolute_href() or source_asset.href) if source_asset else href,
            extra_fields=deepcopy(source_asset.extra_fields) if source_asset else {},
        ))
        projection = ProjectionExtension.ext(item, add_if_missing=True)
        projection.shape, projection.transform = [height, width], transform
        projection.wkt2 = crs.to_wkt()
        tasks = create_tasks(
            _reader, [item.to_dict()], 0, bounds, assets=["data"],
            bounds_crs=crs, dst_crs=crs, width=width, height=height,
            reader_cls=partial(ExportReader, token=token),
        )
        return RasterStack(
            tasks=tasks, timestamp_fn=lambda _: acquisition or datetime.datetime.now(),
            allowed_exceptions=(), width=width, height=height, bounds=bounds,
            dst_crs=crs, band_names=["data"],
        )
    return load_url


if not cache_config.disable:
    raise RuntimeError("Private STAC access requires TITILER_OPENEO_CACHE_DISABLE=true")

StacApiIO.request = catalogue_request
main.stac_client = CallerBackend(STAC_URL + "/", exclude_collections=main.stac_client.exclude_collections)
main.app.endpoints.stac_client = main.stac_client
registry = main.process_registry
for name, factory in (
    ("load_collection", lambda reader: LoadCollection(main.stac_client, reader_cls=reader).load_collection),
    ("load_stac", lambda reader: ExportLoadStac(reader_cls=reader).load_stac),
):
    process = registry[name]
    registry[name] = Process(spec=process.spec, implementation=caller_loader(process.implementation, factory))
process = registry["load_url"]
registry["load_url"] = Process(spec=process.spec, implementation=private_load_url(process.implementation))
app = main.app
original_validation_handler = app.exception_handlers[RequestValidationError]


@app.exception_handler(RequestValidationError)
def validation_error(request, error):
    # Missing login is an authentication failure, even when FastAPI finds it.
    if any(issue["type"] == "missing" and tuple(issue["loc"]) == ("header", "authorization")
           for issue in error.errors()):
        required = AuthenticationRequired()
        return JSONResponse(required.to_dict(), status_code=required.status_code,
                            headers={"WWW-Authenticate": "Bearer"})
    return original_validation_handler(request, error)


app.add_middleware(CallerMiddleware)
