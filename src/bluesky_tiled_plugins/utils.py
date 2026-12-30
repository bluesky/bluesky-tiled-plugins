import collections.abc
import math
import re
from urllib.parse import urlparse
from tiled.utils import path_from_uri

__all__ = [
    "size_from_uri",
    "truncate_json_overflow",
    "compile_template",
    "list_summands",
    "split_table",
]

# If only tiled['client'] is installed we can not use the `size_from_uri` utility
# from tiled.storage, so we provide a fallback implementation here.
# TODO: Remove/refactor in future a release.
try:
    from tiled.storage import size_from_uri
except ImportError:

    def size_from_uri(data_uri: str) -> int:
        """Return the byte length of the asset at `data_uri`.

        A client-side version of the standard tiled's `size_from_uri` utility.
        Only supports assets with a `file://` scheme, assuming they are accessible
        from the local filesystem. For other schemes, returns None.
        """

        if urlparse(data_uri).scheme == "file":
            return path_from_uri(data_uri).stat().st_size
        return None


def truncate_json_overflow(data):
    """Truncate large numerical values to avoid overflow issues when serializing as JSON.

    This preemptively truncates large integers, floats with zero fractional part and infinities
    to fit within the JSON limits for integers, i.e. (-2^53, 2^53 - 1], in case the values are
    implicitly converted during serialization.
    """
    if isinstance(data, collections.abc.Mapping):
        return {k: truncate_json_overflow(v) for k, v in data.items()}
    if isinstance(data, collections.abc.Iterable) and not isinstance(data, str):
        # Handle lists, tuples, arrays, etc., but not strings
        return [truncate_json_overflow(item) for item in data]
    if (
        isinstance(data, (int, float))
        # `inf % 1` is nan, which is truthy: an infinity is tested for explicitly. It must not be
        # stored as a very large float: PostgreSQL returns such a JSON number written out in full,
        # as an integer of hundreds of digits, which can not be serialized again.
        and ((isinstance(data, float) and math.isinf(data)) or not (data % 1))
        and not (1 - 2**53 <= data <= 2**53 - 1)
    ):
        return min(
            max(data, 1 - 2**53), 2**53 - 1
        )  # Truncate integers to fit in JSON (53 bits max)
    return data


def compile_template(template: str, filename: str = "") -> str:
    """Compile a filename template from old-style to new-style Python formatting

    Parameters
    ----------
    template : str
        An old-style Python formatting string, e.g. "%s%s_%06d.tif
    filename : str
        An optional filename to substitute for the first %s in the template.

    Returns
    -------
        A new-style Python formatting string, e.g. "filename_{:06d}.tif"
    """

    def int_replacer(match):
        """Normalize filename template

        Replace an integer format specifier with a new-style format specifier,
        i.e. convert the template string from "old" to "new" Python style,
        e.g. "%s%s_%06d.tif" to "filename_{:06d}.tif"

        """
        flags, width, precision, type_char = match.groups()

        # Handle the flags
        flag_str = ""
        if "-" in flags:
            flag_str = "<"  # Left-align
        if "+" in flags:
            flag_str += "+"  # Show positive sign
        elif " " in flags:
            flag_str += " "  # Space before positive numbers
        if "0" in flags:
            flag_str += "0"  # Zero padding

        # Build width and precision if they exist
        width_str = width if width else ""
        precision_str = f".{precision}" if precision else ""

        # Handle cases like "%6.6d", which should be converted to "{:06d}"
        if precision and width:
            flag_str = "0"
            precision_str = ""
            width_str = str(max(int(precision), int(width)))

        # Construct the new-style format specifier
        return f"{{:{flag_str}{width_str}{precision_str}{type_char}}}"

    result = (
        template.replace("%s", "{:s}", 1).replace("%s", "").replace("{:s}", filename, 1)
    )
    result = re.sub(r"%([-+#0 ]*)(\d+)?(?:\.(\d+))?([d])", int_replacer, result)

    return result


def list_summands(A: int, b: int, repeat: int = 1) -> tuple[int, ...]:
    # Generate a list with repeated b summing up to A; append the remainder if necessary
    # e.g. list_summands(13, 3) = [3, 3, 3, 3, 1]
    # if `repeat = n`, n > 1, copy and repeat the entire result n times
    return tuple([b] * (A // b) + ([A % b] if A % b > 0 else [])) * repeat or (0,)


def split_table(table, max_columns):
    """Split a pyarrow Table into multiple tables with at most `max_columns` columns each."""
    columns = sorted(table.column_names)
    ncols = len(columns)
    part_size = math.ceil(ncols / math.ceil(ncols / max_columns))

    for i in range(0, ncols, part_size):
        yield table.select(columns[i : i + part_size])
