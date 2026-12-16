from tiled.client.utils import retry_context
from tiled.utils import safe_json_dump

# There are methods that IPython will try to call.
# We special-case them because we want to avoid the getattr
# resulting in an unnecessary network hit just to raise
# AttributeError.

IPYTHON_METHODS = {
    "_ipython_canary_method_should_not_exist_",
    "_repr_mimebundle_",
    "_ipython_display_",
}


def request_validation(node, fix_errors, try_reading, ignore_errors):
    """Ask the server to validate a node: a BlueskyRun, a stream or a data key."""
    for attempt in retry_context():
        with attempt:
            response = node.context.http_client.post(
                node.uri.replace("/api/v1/metadata/", "/custom/validate/", 1),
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
