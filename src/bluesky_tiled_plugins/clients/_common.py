import warnings

import httpx2
from tiled.client.utils import handle_error, retry_context
from tiled.utils import safe_json_dump

from ..writing.validator import ValidationException

# There are methods that IPython will try to call.
# We special-case them because we want to avoid the getattr
# resulting in an unnecessary network hit just to raise
# AttributeError.

IPYTHON_METHODS = {
    "_ipython_canary_method_should_not_exist_",
    "_repr_mimebundle_",
    "_ipython_display_",
}


def request_validation(context, uri, fix_errors, try_reading, ignore_errors):
    """Ask the server to validate the node at the URI: a run, a stream or a data key."""
    for attempt in retry_context(context):
        with attempt:
            response = context.http_client.post(
                uri.replace("/api/v1/metadata/", "/custom/validate/", 1),
                params={"fix": fix_errors, "read": try_reading},
                content=safe_json_dump({"ignore_errors": ignore_errors}),
            )
    return response


def write_validation_notes(run, notes):
    """Append the notes to the metadata of the run, skipping the ones already there."""
    existing_notes = list(run.metadata.get("notes", []))
    # Preserve order, drop duplicates so repeat validation is idempotent.
    merged_notes = list(dict.fromkeys(existing_notes + notes))
    if merged_notes != existing_notes:
        run.update_metadata({"notes": merged_notes}, drop_revision=True)


def validate_remotely(
    context,
    uris,
    get_run,
    fix_errors=True,
    try_reading=True,
    raise_on_error=False,
    ignore_errors=None,
    write_notes=True,
    unsupported=None,
):
    """Validate the nodes at the given URIs by the server, one request each.

    Validation stops at the first node that fails; the notes on the nodes validated
    (and fixed) before it are still warned about and, if `write_notes`, recorded in
    the metadata of the BlueskyRun returned by `get_run()`.

    If the server fails to validate the data, an exception is raised if
    `raise_on_error`, otherwise a warning is issued; except when the server has no
    validation endpoint and `unsupported` is given: it is then called and its result
    returned instead.

    Returns True if all the nodes are valid, False otherwise.
    """
    notes, failure, cause = [], None, None
    for uri in uris:
        response = request_validation(
            context, uri, fix_errors, try_reading, ignore_errors
        )
        try:
            content = handle_error(response).json()
        except httpx2.HTTPStatusError as e:
            if response.status_code == httpx2.codes.NOT_FOUND and unsupported:
                return unsupported()
            cause = e
            failure = (
                "Remote validation request failed with status code "
                f"{response.status_code}: {response.text}"
            )
            break

        if not content.get("valid"):
            failure = "Remote validation failed: " + "; ".join(content.get("notes", []))
            break

        notes.extend(content.get("notes", []))

    run = get_run() if failure or (notes and write_notes) else None

    if notes and write_notes:
        write_validation_notes(run, notes)

    for note in notes:
        warnings.warn(note, stacklevel=3)

    if failure:
        if raise_on_error:
            raise ValidationException(failure, run.item["id"]) from cause
        if cause is not None:
            # The data was not found invalid: the server could not validate it
            warnings.warn(failure, stacklevel=3)
        return False

    return True
