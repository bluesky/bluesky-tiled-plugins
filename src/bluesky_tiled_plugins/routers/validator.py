import re
from typing import Optional

import anyio
import pydantic
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from starlette.status import HTTP_400_BAD_REQUEST, HTTP_500_INTERNAL_SERVER_ERROR
from tiled.catalog import orm
from tiled.catalog.adapter import CatalogArrayAdapter, CatalogTableAdapter
from tiled.ndslice import NDSlice
from tiled.server.authentication import (
    check_scopes,
    get_current_access_tags,
    get_current_principal,
    get_current_scopes,
    get_session_state,
)
from tiled.server.dependencies import get_entry, get_root_tree
from tiled.server.schemas import Principal
from tiled.server.settings import Settings, get_settings
from tiled.server.utils import record_timing
from tiled.structures.core import Spec, StructureFamily
from tiled.structures.data_source import Management
from tiled.type_aliases import AccessTags, Scopes
from tiled.utils import ensure_awaitable

from ..tracing import span_in_trace
from ..writing.validator import (
    AssetValidationException,
    StructureValidationException,
    validate_data_source,
)

# The data sources of a run are validated concurrently, each opening its files in a
# worker thread. Keep well below the default limit of 40 threads, which the server
# shares with all other requests.
MAX_CONCURRENT_VALIDATIONS = 4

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


async def _refreshed(node):
    """A new adapter of the same node, with its data sources as currently stored."""
    statement = (
        select(orm.Node)
        .where(orm.Node.id == node.node.id)
        .options(
            selectinload(orm.Node.data_sources).selectinload(orm.DataSource.structure)
        )
    )
    async with node.context.session() as db:
        return type(node)(node.context, (await db.execute(statement)).scalar())


def _ignored(error, ignore_errors) -> bool:
    return any(re.search(ptrn, str(error)) for ptrn in ignore_errors)


async def _read(node):
    """Read a sample of the data of the node: the corner elements of an array, or the
    entire table."""
    if isinstance(node, CatalogArrayAdapter):
        ndim = len(node.structure().shape)
        await node.read(slice=NDSlice((0,) * ndim))
        await node.read(slice=NDSlice((-1,) * ndim))
    elif isinstance(node, CatalogTableAdapter):
        await node.read()


async def _validate_in_thread(data_node, data_source, fix, limiter, outcomes, job):
    """Validate the data source of the (stream name, data key, node) data node in a
    worker thread, when the limiter allows; store the result, or the exception raised,
    as `outcomes[job]`."""
    stream_name, dkey_name, node = data_node
    async with limiter:
        with span_in_trace(
            "btp.validate.data_source",
            stream=stream_name,
            data_key=dkey_name,
            mimetype=data_source.mimetype,
            assets=len(data_source.assets),
        ):
            try:
                outcomes[job] = await ensure_awaitable(
                    validate_data_source,
                    data_source,
                    fix_errors=fix,
                    metadata=node.metadata(),
                    adapters_by_mimetype=node.context.adapters_by_mimetype,
                )
            except Exception as e:
                outcomes[job] = e


async def validate_entry(
    entry, fix: bool, read: bool, ignore_errors: Optional[list[str]] = None
) -> tuple[bool, list[str]]:
    """Validate the data of a BlueskyRun, a BlueskyEventStream or a single data key.

    The structure of every external data source is checked against the data, and
    corrected if it does not match and `fix` is set; then, if `read` is set, a sample
    of the data of every data key is read. An error whose message matches one of the
    `ignore_errors` patterns is noted but does not fail the validation.

    Returns (valid, notes). If not `valid`, the notes describe the first failure.
    """
    ignore_errors = ignore_errors or []
    nodes = await _data_nodes(entry)

    # Validating a data source opens every one of its files, which can take a long
    # time: this is done for all data sources concurrently, in worker threads, to keep
    # the event loop free to serve other requests (including the health checks of the
    # server). Database access stays sequential: a SQLite catalog may have a single
    # connection, which concurrent sessions can not share.
    jobs = [
        (index, data_source)
        for index, (_, _, node) in enumerate(nodes)
        for data_source in await node.data_sources(include_assets=True)
        if data_source.management == Management.external
    ]
    outcomes = [None] * len(jobs)
    limiter = anyio.Semaphore(MAX_CONCURRENT_VALIDATIONS)
    with span_in_trace("btp.validate.structure", data_sources=len(jobs), fix=fix):
        async with anyio.create_task_group() as tg:
            for job, (index, data_source) in enumerate(jobs):
                tg.start_soon(
                    _validate_in_thread,
                    nodes[index],
                    data_source,
                    fix,
                    limiter,
                    outcomes,
                    job,
                )

    notes, fixed = [], set()
    for (index, data_source), outcome in zip(jobs, outcomes):
        stream_name, dkey_name, node = nodes[index]
        title = f"'{stream_name}/{dkey_name}'"
        if isinstance(outcome, Exception):
            if _ignored(outcome, ignore_errors):
                notes.append(f"Ignored error during validation of {title}: {outcome}")
                continue
            if isinstance(outcome, AssetValidationException):
                return False, [f"Asset validation of {title} failed: {outcome}"]
            if isinstance(outcome, StructureValidationException):
                return False, [f"Structure validation of {title} failed: {outcome}"]
            raise HTTPException(
                status_code=HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Unexpected error during validation of {title}: {outcome}",
            )

        valid_data_source, _notes = outcome
        notes.extend(f"Structure validation of {title}: {note}" for note in _notes)
        # If the data source was modified during validation, update it on the server
        if _notes or (data_source != valid_data_source):
            await node.put_data_source(valid_data_source, patch=None)
            fixed.add(index)
            # Tiled publishes the update on the stream of the node, and then keeps that
            # stream for as long as one that is still being written. A run is validated
            # when it is complete, so nothing else follows the update: close the stream.
            if node.context.streaming_cache:
                await node.context.streaming_cache.close(node.node.id)

    if read:
        for index, (stream_name, dkey_name, node) in enumerate(nodes):
            try:
                # A node whose data source was fixed is reloaded to read with the new structure
                with span_in_trace(
                    "btp.validate.read", stream=stream_name, data_key=dkey_name
                ):
                    await _read(await _refreshed(node) if index in fixed else node)
            except Exception as e:
                msg = f"Error while reading '{stream_name}/{dkey_name}': {e}"
                if not _ignored(e, ignore_errors):
                    raise HTTPException(
                        status_code=HTTP_500_INTERNAL_SERVER_ERROR, detail=msg
                    )
                notes.append(msg)

    return True, notes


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
    entry = await get_entry(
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
    # Timed as a phase of the request by Tiled: a span in its trace and an entry in
    # the Server-Timing header of the response
    with record_timing(request.state.metrics, "validate"):
        valid, notes = await validate_entry(
            entry, fix=fix, read=read, ignore_errors=body.ignore_errors
        )
    return ValidationResponse(valid=valid, notes=notes)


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
    # The POST version of the same endpoint also accepts a list of errors to ignore
    return await post_validate_operation(
        path,
        PostValidationRequest(),
        request,
        fix,
        read,
        settings,
        principal,
        root_tree,
        session_state,
        authn_access_tags,
        authn_scopes,
    )
