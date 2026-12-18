"""Read private STAC items and Datalab exports with the caller's token."""

from functools import partial
from typing import Annotated

import attr
import pystac
import requests
from jinja2 import ChoiceLoader, DictLoader
from fastapi import HTTPException, Path
from starlette.requests import Request
from starlette.responses import JSONResponse
from pystac_client.exceptions import APIError
from pystac_client.stac_api_io import StacApiIO
from titiler.stacapi import main
from titiler.stacapi.backend import STACAPIBackend, cache_config
from titiler.stacapi.dependencies import ItemIdParams
from titiler.stacapi.reader import STACAPIReader, SimpleSTACReader
from titiler.stacapi.settings import STACAPISettings

from export_access import (
    CALLER, TOKEN_ATTRIBUTE, TIMEOUT, CallerMiddleware, DirectCOGReader,
    WorkspaceEnv, asset_options, bearer_token, catalogue_text,
)


def item_with_auth(request: Request, collection_id: Annotated[str, Path()],
                   item_id: Annotated[str, Path()]) -> pystac.Item:
    token = bearer_token(request)
    headers = {"Authorization": "Bearer " + token} if token else {}
    # Check catalogue access again even when this token was used before.
    try:
        with requests.post(
            request.app.state.stac_url.rstrip("/") + "/search",
            json={"collections": [collection_id], "ids": [item_id]},
            headers=headers, timeout=TIMEOUT, allow_redirects=False,
        ) as response:
            if response.status_code in {401, 403}:
                raise HTTPException(response.status_code, "The catalogue denied access")
            if response.status_code != 200:
                raise HTTPException(502, "The catalogue request failed")
            items = response.json().get("features", [])
        if not items:
            raise HTTPException(404, "The catalogue item is unavailable")
        item = pystac.Item.from_dict(items[0])
    except requests.RequestException:
        raise HTTPException(502, "The catalogue is unavailable") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(502, "The catalogue returned an invalid item") from None
    if item.id != item_id or item.collection_id != collection_id:
        raise HTTPException(502, "The catalogue returned another item")
    setattr(item, TOKEN_ATTRIBUTE, token)
    return item


@attr.s
class EOEPCAReader(STACAPIReader):
    ctx = attr.ib(default=WorkspaceEnv)
    reader = attr.ib(default=DirectCOGReader)

    def _get_asset_info(self, asset):
        return asset_options(self.input, asset, super()._get_asset_info(asset),
                             getattr(self.input, TOKEN_ATTRIBUTE, ""))


CATALOGUE_URL = STACAPISettings().stac_api_url.rstrip("/")
ORIGINAL_REQUEST = StacApiIO.request


def catalogue_request(self, href, method=None, headers=None, parameters=None):
    if (body := catalogue_text(href, CATALOGUE_URL, method, headers, parameters)) is not None:
        return body
    return ORIGINAL_REQUEST(self, href, method=method, headers=headers, parameters=parameters)


@attr.s
class ExportMosaicReader(SimpleSTACReader):
    token = attr.ib(default="", repr=False)
    ctx = attr.ib(default=WorkspaceEnv)
    reader = attr.ib(default=DirectCOGReader)

    def _get_asset_info(self, asset):
        return asset_options(self.input, asset, super()._get_asset_info(asset), self.token)


class ExportMosaicBackend(STACAPIBackend):
    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.reader = partial(ExportMosaicReader, token=CALLER.get())

    def _get_collection(self, collection_id):
        try:
            return super()._get_collection(collection_id)
        except APIError as error:
            self.catalogue_error(error)

    def get_assets(self, *args, **kwargs):
        try:
            return super().get_assets(*args, **kwargs)
        except APIError as error:
            self.catalogue_error(error)

    @staticmethod
    def catalogue_error(error):
        code = getattr(error, "status_code", None)
        raise HTTPException(code if code in {401, 403, 404} else 502,
                            "The catalogue denied or failed the request") from None


app = main.app
if not cache_config.disable:
    raise RuntimeError("Private STAC access requires TITILER_STACAPI_CACHE_DISABLE=true")
app.dependency_overrides[ItemIdParams] = item_with_auth
StacApiIO.request = catalogue_request
main.stac.reader = EOEPCAReader
main.collection.backend = ExportMosaicBackend
main.ogc_endpoints.backend = ExportMosaicBackend
app.add_middleware(CallerMiddleware)

# The stock WMTS template omits the REST route prefix.
template_name = "wmts-getcapabilities_1.0.0.xml"
loader = main.templates.env.loader
template, _, _ = loader.get_source(main.templates.env, template_name)
old_path = "{{ request.base_url }}{{ layer.collection }}/default/"
if old_path not in template:
    raise RuntimeError("Review the WMTS template for this TiTiler version")
main.templates.env.loader = ChoiceLoader([
    DictLoader({template_name: template.replace(old_path, "{{ request.base_url }}layers/{{ layer.collection }}/default/")}),
    loader,
])


@app.exception_handler(ValueError)
async def empty_wms_layers(request: Request, error: ValueError):
    # TiTiler 2.3.0 cannot build WMS bounds when the caller has no layers.
    if (request.url.path.rstrip("/").endswith("/wms")
            and str(error) == "not enough values to unpack (expected 4, got 0)"):
        return JSONResponse({"detail": "No WMS layers are available"}, status_code=404)
    raise error
