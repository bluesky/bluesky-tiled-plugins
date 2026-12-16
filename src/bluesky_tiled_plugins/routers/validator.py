import functools
import re

import anyio
from fastapi import APIRouter
from tiled.server.dependencies import get_entry, get_root_tree
from tiled.server.authentication import check_scopes
from fastapi import HTTPException
import pydantic
from ..writing.validator import (
    validate_data_source,
    StructureValidationException,
    AssetValidationException,
)

from typing import Optional
from fastapi import Request, Depends, Query, Security

from tiled.structures.core import Spec, StructureFamily
from tiled.structures.data_source import Management
from tiled.type_aliases import AccessTags, Scopes
from tiled.server.authentication import (
    get_current_access_tags,
    get_current_principal,
    get_current_scopes,
    get_session_state,
)
from sqlalchemy import select
from tiled.catalog import orm
from tiled.catalog.adapter import CatalogArrayAdapter, CatalogTableAdapter
from tiled.ndslice import NDSlice
from tiled.server.settings import Settings, get_settings
from tiled.server.schemas import Principal

from starlette.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_500_INTERNAL_SERVER_ERROR,
)


router = APIRouter()


class ValidationResponse(pydantic.BaseModel):
    valid: bool
    notes: list[str]


class PostValidationRequest(pydantic.BaseModel):
    ignore_errors: Optional[list[str]] = None


async def _data_nodes(entry) -> list[tuple[str, str, object]]:
    """List the data nodes of the given entry as (stream name, data key, node).

    The entry is either a BlueskyRun (all data keys of all its streams), a
    BlueskyEventStream (all its data keys) or a single data key of a stream.
    This allows a client to validate a large run piecemeal, one data key per request.
    """
    if Spec("BlueskyRun", version="3.0") in entry.specs:
        nodes = []
        for stream_name, stream_node in await entry.items_range(0, None):
            for dkey_name, dkey_node in await stream_node.items_range(0, None):
                nodes.append((stream_name, dkey_name, dkey_node))
        return nodes

    if Spec("BlueskyEventStream", version="3.0") in entry.specs:
        return [
            (entry.key, dkey_name, dkey_node)
            for dkey_name, dkey_node in await entry.items_range(0, None)
        ]

    if entry.structure_family != StructureFamily.container:
        # Only a data key of a stream: the data source of any other node is not ours to fix
        statement = select(orm.Node.key, orm.Node.specs).where(
            orm.Node.id == entry.node.parent
        )
        async with entry.context.session() as db:
            parent = (await db.execute(statement)).one_or_none()
        if parent and Spec("BlueskyEventStream", version="3.0") in (
            Spec(**spec) for spec in parent.specs
        ):
            return [(parent.key, entry.key, entry)]

    raise HTTPException(
        status_code=HTTP_400_BAD_REQUEST,
        detail=(
            f"Entry '{entry.key}' is not a BlueskyRun, a BlueskyEventStream "
            "or a data key of a stream; cannot validate."
        ),
    )


async def validate_entry_structure(
    entry, fix: bool, ignore_errors: Optional[list[str]] = None
) -> tuple[bool, list[str]]:
    """Validate the structure of data sources in the given entry.

    Parameters:
    ----------
    entry: Entry
        The entry whose data sources should be validated: a BlueskyRun,
        a BlueskyEventStream or a single data key of a stream.
    fix: bool
        If True, attempt to correct any structural issues in the data sources.
    ignore_errors: list[str], optional
        A list of (parts of) error messages to ignore during validation. If an error message
        matches any in this list, it will be included in the notes, but the validation for
        the remaining data sources will continue.

    Returns:
    -------
    valid: bool
        True if all data sources are valid (or were successfully fixed), False otherwise.
    notes: list[str]
        A list of notes detailing any issues found and/or corrections made during validation.
        If `valid` is False, this list will contain descriptions of the validation failures.
    """
    notes = []
    ignore_errors = ignore_errors or []
    for stream_name, dkey_name, dkey_node in await _data_nodes(entry):
        for data_source in await dkey_node.data_sources(include_assets=True):
            if data_source.management == Management.external:
                try:
                    # This opens every file of the data source, which can take minutes for
                    # large runs; run it in a worker thread to keep the event loop free to
                    # serve other requests (including the health checks of the server).
                    valid_data_source, _notes = await anyio.to_thread.run_sync(
                        functools.partial(
                            validate_data_source,
                            data_source,
                            fix_errors=fix,
                            metadata=dkey_node.metadata(),
                            adapters_by_mimetype=dkey_node.context.adapters_by_mimetype,
                        )
                    )
                    notes.extend(
                        [
                            f"Structure validation of '{stream_name}/{dkey_name}': {note}"
                            for note in _notes
                        ]
                    )

                except AssetValidationException as e:
                    msg = f"Asset validation of '{stream_name}/{dkey_name}' failed: {e}"
                    if any(re.search(ptrn, str(e)) for ptrn in ignore_errors):
                        notes.append(
                            f"Ignored error during validation of '{stream_name}/{dkey_name}': {e}"
                        )
                        continue
                    return False, [msg]

                except StructureValidationException as e:
                    msg = f"Structure validation of '{stream_name}/{dkey_name}' failed: {e}"
                    return False, [msg]

                except Exception as e:
                    if any(re.search(ptrn, str(e)) for ptrn in ignore_errors):
                        notes.append(
                            f"Ignored error during validation of '{stream_name}/{dkey_name}': {e}"
                        )
                        continue

                    msg = f"Unexpected error during validation of '{stream_name}/{dkey_name}': {e}"
                    raise HTTPException(
                        status_code=HTTP_500_INTERNAL_SERVER_ERROR, detail=msg
                    )

                # If the data source was modified during validation, update it on the server
                if _notes or (data_source != valid_data_source):
                    await dkey_node.put_data_source(valid_data_source, patch=None)

    return True, notes


async def validate_entry_reading(entry, ignore_errors=None):
    """Validate that data can be read from all arrays and tables in the given entry.

    Parameters
    ----------
    entry: Entry
        The entry whose data should be validated for reading: a BlueskyRun,
        a BlueskyEventStream or a single data key of a stream.
    ignore_errors: list[str], optional
        A list of (parts of) error messages to ignore during validation. If an error message
        matches any in this list, it will be included in the notes, but the validation for
        the remaining data will continue.
    """

    notes = []
    ignore_errors = ignore_errors or []
    for stream_name, dkey_name, dkey_node in await _data_nodes(entry):
        if isinstance(dkey_node, CatalogArrayAdapter):
            # Try to read the first and last elements of the array
            try:
                shape = dkey_node.structure().shape
                idx_left_top = NDSlice((0,) * len(shape))
                await dkey_node.read(slice=idx_left_top)
                idx_right_bottom = NDSlice((-1,) * len(shape))
                await dkey_node.read(slice=idx_right_bottom)
            except Exception as e:
                msg = f"Error while reading '{stream_name}/{dkey_name}': {e}"
                if any(re.search(msg, str(e)) for msg in ignore_errors):
                    notes.append(msg)
                    continue

                raise HTTPException(
                    status_code=HTTP_500_INTERNAL_SERVER_ERROR, detail=msg
                )

        elif isinstance(dkey_node, CatalogTableAdapter):
            # Try to read the entire table
            try:
                await dkey_node.read()
            except Exception as e:
                msg = f"Error while reading '{stream_name}/{dkey_name}': {e}"
                if any(re.search(msg, str(e)) for msg in ignore_errors):
                    notes.append(msg)
                    continue

                raise HTTPException(
                    status_code=HTTP_500_INTERNAL_SERVER_ERROR, detail=msg
                )

    return True, notes


@router.get("/validate/{path:path}")
async def get_validate_operation(
    path: str,
    request: Request,
    fix: Optional[bool] = Query(
        False, description="Attempt to correct structure to match data."
    ),
    read: Optional[bool] = Query(
        False,
        description="Attempt to read data from each data source to validate access and integrity.",
    ),
    settings: Settings = Depends(get_settings),
    principal: Optional[Principal] = Depends(get_current_principal),
    root_tree=Depends(get_root_tree),
    session_state: dict = Depends(get_session_state),
    authn_access_tags: Optional[AccessTags] = Depends(get_current_access_tags),
    authn_scopes: Scopes = Depends(get_current_scopes),
    _=Security(check_scopes, scopes=["read:data", "read:metadata", "write:metadata"]),
):
    fetch_entry = functools.partial(
        get_entry,
        path,
        ["read:data", "read:metadata", "write:metadata"],
        principal,
        authn_access_tags,
        authn_scopes,
        root_tree,
        session_state,
        request.state.metrics,
        None,
        getattr(request.app.state, "access_policy", None),
    )

    # First validate the structure of the data sources
    valid, notes = await validate_entry_structure(await fetch_entry(), fix=fix)

    # If structure is valid and reading validation is requested, validate reading;
    # fetch the entry again, since its data sources may have been fixed above.
    if valid and read:
        valid, _notes = await validate_entry_reading(await fetch_entry())
        notes.extend(_notes)

    return ValidationResponse(valid=valid, notes=notes)


@router.post("/validate/{path:path}")
async def post_validate_operation(
    path: str,
    body: PostValidationRequest,
    request: Request,
    fix: Optional[bool] = Query(
        False, description="Attempt to correct structure to match data."
    ),
    read: Optional[bool] = Query(
        False,
        description="Attempt to read data from each data source to validate access and integrity.",
    ),
    settings: Settings = Depends(get_settings),
    principal: Optional[Principal] = Depends(get_current_principal),
    root_tree=Depends(get_root_tree),
    session_state: dict = Depends(get_session_state),
    authn_access_tags: Optional[AccessTags] = Depends(get_current_access_tags),
    authn_scopes: Scopes = Depends(get_current_scopes),
    _=Security(check_scopes, scopes=["read:data", "read:metadata", "write:metadata"]),
):
    # POST version of the same endpoint, to allow for longer parameters (e.g. ignore_errors)
    fetch_entry = functools.partial(
        get_entry,
        path,
        ["read:data", "read:metadata", "write:metadata"],
        principal,
        authn_access_tags,
        authn_scopes,
        root_tree,
        session_state,
        request.state.metrics,
        None,
        getattr(request.app.state, "access_policy", None),
    )

    # First validate the structure of the data sources, with any specified ignored errors
    valid, notes = await validate_entry_structure(
        await fetch_entry(), fix=fix, ignore_errors=body.ignore_errors
    )

    # If structure is valid and reading validation is requested, validate reading;
    # fetch the entry again, since its data sources may have been fixed above.
    if valid and read:
        valid, _notes = await validate_entry_reading(
            await fetch_entry(), ignore_errors=body.ignore_errors
        )
        notes.extend(_notes)

    return ValidationResponse(valid=valid, notes=notes)
