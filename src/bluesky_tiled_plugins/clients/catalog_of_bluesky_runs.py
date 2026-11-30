import collections.abc
import copy
import functools
import numbers
import operator
from typing import Any

from tiled.client.container import Container
from tiled.client.utils import handle_error, retry_context
from tiled.queries import Comparison, Eq, KeyLike, KeyLookup, Like
from tiled.utils import safe_json_dump

from ..queries import RawMongo, ScanIDRange, TimeRange, _PartialUID, _ScanID
from .bluesky_run import BlueskyRunV2, BlueskyRunV3

# Queries whose `key` is matched against the node key (the run uid) rather
# than being a path into the metadata.
_NODE_KEY_QUERIES = (KeyLookup, KeyLike)


class CatalogOfBlueskyRuns(Container):
    """
    This adds some bluesky-specific conveniences to the standard client Container.

    >>> catalog.scan_id[1234]  # scan_id lookup
    >>> catalog.uid["9acjef"]  # (partial) uid lookup
    >>> catalog[1234]  # automatically do scan_id lookup for positive integer
    >>> catalog["9acjef"]  # automatically do (partial) uid lookup for string
    >>> catalog[-5]  # automatically do catalog.values()[-N] for negative integer
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scan_id = IndexCallable(self._lookup_by_scan_id)
        self.uid = IndexCallable(self._lookup_by_partial_uid)
        self._v1 = None

    def __repr__(self):
        # This is a copy/paste of the general-purpose implementation
        # tiled.utils.node_repr
        # with some modifications to extract scan_id from the metadata.
        sample = self.items()[:10]
        # Use scan_id (int) if defined; otherwise fall back to uid.
        sample_reprs = [
            repr(value.metadata.get("start", {}).get("scan_id", key))
            for key, value in sample
        ]
        out = "<Catalog {"
        # Always show at least one.
        if sample_reprs:
            out += sample_reprs[0]
        # And then show as many more as we can fit on one line.
        counter = 1
        for sample_repr in sample_reprs[1:]:
            if len(out) + len(sample_repr) > 60:  # character count
                break
            out += ", " + sample_repr
            counter += 1
        approx_len = operator.length_hint(self)  # cheaper to compute than len(node)
        # Are there more in the node that what we displayed above?
        if approx_len > counter:
            out += f", ...}} ~{approx_len} entries>"
        else:
            out += "}>"
        return out

    @property
    def v1(self):
        "Accessor to legacy interface."
        if self._v1 is None:
            from databroker.v1 import Broker

            self._v1 = Broker(self)
            self._v1._version = "1.0"
        return self._v1

    @property
    def v2(self):
        structure_clients = copy.copy(self.structure_clients)
        structure_clients.set("BlueskyRun", lambda: BlueskyRunV2)
        return CatalogOfBlueskyRuns(
            self.context, item=self.item, structure_clients=structure_clients
        )

    @property
    def v3(self):
        if not self.is_sql:
            raise NotImplementedError("v3 is only available for SQL-based catalogs.")

        structure_clients = copy.copy(self.structure_clients)
        structure_clients.set("BlueskyRun", lambda: BlueskyRunV3)
        return CatalogOfBlueskyRuns(
            self.context, item=self.item, structure_clients=structure_clients
        )

    @functools.cached_property
    def is_sql(self):
        for spec in self.specs:
            if spec.name == "CatalogOfBlueskyRuns":
                return bool(spec.version and spec.version.startswith("3."))
        return False

    @functools.cached_property
    def _supports_key_like(self):
        # Only use `key_like` queries when the server supports and advertises it.
        return "key_like" in self.context.server_info.queries

    def _partial_uid_query(self, partial_uid):
        """The query used to match runs whose uid starts with `partial_uid`.

        A run's key is its uid, so matching on the key (`KeyLike`) uses the
        catalog's indexed `key` column. The alternative, `Like` on the `start.uid`
        metadata field, cannot use an index and scans every run in the catalog (slow).
        """
        if self._supports_key_like:
            return KeyLike(partial_uid, before=False)
        return Like("start.uid", f"{partial_uid}%")

    def __getitem__(self, key):
        # For convenience and backward-compatiblity reasons, we support
        # some "magic" here that is helpful in an interactive setting.
        if isinstance(key, str):
            # CASE 1: Interpret key as a uid or partial uid.
            # A uid from bluesky is a UUID4, 36 characters, so the length
            # tells which it is, and the matching lookup is tried first: one
            # request in either case. The other lookup is only a fallback, to
            # keep keys that are not UUID4s reachable.
            if len(key) == 36:
                # This looks like a full uid. Try direct lookup first.
                try:
                    return super().__getitem__(key)
                except KeyError:
                    # It may be the first 36 characters of a longer key.
                    pass
                return self._lookup_by_partial_uid(key)
            try:
                return self._lookup_by_partial_uid(key)
            except (ValueError, KeyError) as error:
                # The key is too short to be a partial uid, or more than one
                # run starts with it. It may still be the whole key of some
                # child node that is not keyed by a UUID4, as nothing actually
                # enforces that all children of a CatalogOfBlueskyRuns adhere
                # to UUID4 keys. Thus, we fall back to resolve a key like
                # "scan1" beside "scan10". (An empty key is not looked
                # up: it would fetch this catalog itself.)
                # When the search matched on the node key (KeyLike), no match
                # also means no such key, and the KeyError stands. The other queries
                # match on the `start.uid` metadata; a child node that is not a Bluesky
                # run does not have it, so no match there says nothing about the key.
                searched_key = self.is_sql and self._supports_key_like
                conclusive = searched_key and isinstance(error, KeyError)
                if key.strip("/") and not conclusive:
                    try:
                        return super().__getitem__(key)
                    except KeyError:
                        pass
                raise
        if isinstance(key, numbers.Integral):
            if key > 0:
                # CASE 2: Interpret key as a scan_id.
                return self._lookup_by_scan_id(int(key))
            # CASE 3: Interpret key as a recently lookup, as in
            # `catalog[-1]` is the latest entry.
            key = int(key)
            return self.values()[key]
        if isinstance(key, slice):
            if (key.start is None) or (key.start >= 0):
                raise ValueError(
                    "For backward-compatibility reasons, slicing here "
                    "is limited to negative indexes. "
                    "Use .values() to slice how you please."
                )
            return self.values()[key]
        if isinstance(key, collections.abc.Iterable):
            # We know that isn't a str because we check that above.
            # Recurse.
            return [self[item] for item in key]
        raise ValueError(
            "Indexing expects a string, an integer, or a collection of strings and/or integers."
        )

    def _lookup_by_scan_id(self, scan_id):
        results = self.search(Eq("start.scan_id", scan_id))
        if not results:
            raise KeyError(f"No match for scan_id={scan_id}")
        # Return latest match.
        return results.values().last()

    def _lookup_by_partial_uid(self, partial_uid):
        if len(partial_uid) < 5:
            raise ValueError(
                f"Partial uid {partial_uid!r} is too short. It must include at least 5 characters."
            )
        if self.is_sql:
            query = self._partial_uid_query(partial_uid)
        else:
            query = _PartialUID(partial_uids=[partial_uid])
        results = self.search(query).values().head(2)
        if len(results) > 1:
            raise ValueError(
                f"Partial uid {partial_uid} has multiple matches. Include more characters to get a unique match."
            )
        if not results:
            raise KeyError(f"No match for partial_uid {partial_uid}")
        # There is one unique result.
        return results[0]

    def get_serializer(self):
        from tiled.server.app import get_root_tree

        if not hasattr(self.context.http_client, "app"):
            raise NotImplementedError("Only works on local application.")
        tree = self.context.http_client.app.dependency_overrides[get_root_tree]()
        return tree.get_serializer()

    def search(self, query):
        # These query types were formerly handled server side by specially-registered
        # queries. Now that are transformed client side into generic queries that
        # come standard with the Tiled server.

        # Some need to be expressed as a chain of queries.
        if isinstance(query, TimeRange):
            result = self
            if query.since:
                result = Container.search(
                    result, Comparison("ge", "start.time", query.since)
                )
            if query.until:
                result = Container.search(
                    result, Comparison("lt", "start.time", query.until)
                )
        # For backward-compatiblity, accept a dict and interpret it as a Mongo
        # query against the 'start' documents.
        elif isinstance(query, _ScanID):
            if len(query.scan_ids) > 1:
                raise ValueError(
                    "Search on multiple ScanIDs in one query is no longer supported."
                )
            (scan_id,) = query.scan_ids
            query = Eq("start.scan_id", int(scan_id))
            result = super().search(query)
        elif isinstance(query, _PartialUID):
            if len(query.partial_uids) > 1:
                raise ValueError(
                    "Search on multiple PartialUIDs in one query is no longer supported."
                )
            (partial_uid,) = query.partial_uids
            if self.is_sql:
                query = self._partial_uid_query(partial_uid)
            else:
                query = _PartialUID(partial_uids=[partial_uid])
            result = super().search(query)
        elif isinstance(query, ScanIDRange):
            ge = Comparison("ge", "start.scan_id", query.start_id)
            lt = Comparison("lt", "start.scan_id", query.end_id)
            result = super().search(ge).search(lt)
        elif isinstance(query, dict):
            query = RawMongo(start=query)
            result = super().search(query)
        else:
            # For queries on metadata, `key` is a path into the metadata;
            # default to searching the RunStart document. For the queries in
            # _NODE_KEY_QUERIES, `key` is matched against the node key (the run uid).
            if (
                hasattr(query, "key")
                and not isinstance(query, _NODE_KEY_QUERIES)
                and not (
                    query.key.startswith("start.") or query.key.startswith("stop.")
                )
            ):
                query = copy.copy(query)
                query.key = f"start.{query.key}"
            result = super().search(query)
        return result

    def post_document(self, name, doc):
        link = self.item["links"]["self"].replace("/metadata", "/documents", 1)
        for attempt in retry_context():
            with attempt:
                response = self.context.http_client.post(
                    link, content=safe_json_dump({"name": name, "doc": doc})
                )
                handle_error(response)


class IndexCallable:
    """
    DEPRECATED and no longer used internally

    Provide getitem syntax for functions

    >>> def inc(x):
    ...     return x + 1

    >>> I = IndexCallable(inc)
    >>> I[3]
    4

    Vendored from dask
    """

    __slots__ = ("fn",)

    def __init__(self, fn: Any) -> None:
        self.fn = fn

    def __getitem__(self, key: str) -> Any:
        return self.fn(key)
