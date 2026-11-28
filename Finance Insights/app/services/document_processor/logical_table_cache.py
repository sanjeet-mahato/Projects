
import json
import time
from collections import OrderedDict
from threading import RLock

from app.services.apploadconfig import config
from app.services.redis_service import RedisService
from app.services.document_processor.logical_table import LogicalTable


class LogicalTableCache:
    """Manage application-memory and Redis caches for logical tables."""

    def __init__(self):
        """Initialize Redis connection, cache configuration and local state."""
        cache_config = config["logical_table_cache"]

        # Configuration properties.
        self.redis = RedisService()
        self.table_types = cache_config["table_types"]
        self.cache_ttl = cache_config["cache_ttl"]
        self.max_memory = cache_config["max_memory_mb"] * 1024 * 1024
        self.average_bytes_per_cell = cache_config["average_bytes_per_cell"]

        # Runtime properties.
        # (username, table_type, table_id) -> (table, expiry, estimated_size)
        self._cache = OrderedDict()
        self._cache_memory = 0

        # Protect shared application-memory state across concurrent requests.
        self._lock = RLock()

    # ---------------------------------------------------------------------
    # Cache utilities
    # ---------------------------------------------------------------------

    def _estimate_memory(self, table):
        """Estimate table memory using its cell count and average bytes per cell."""
        return (
            len(table.data)
            * len(table.headers)
            * self.average_bytes_per_cell
        )

    def _remove_cache_entry(self, key):
        """Remove a local cache entry and update the estimated memory usage."""
        entry = self._cache.pop(key, None)

        if entry is not None:
            self._cache_memory -= entry[2]

    def _evict_expired(self):
        """Remove expired entries from the least-recently-used end."""
        now = time.monotonic()

        # Entries are ordered by recent access, and sliding expiry follows that order.
        while self._cache:
            key, (_, expiry, _) = next(iter(self._cache.items()))

            if expiry > now:
                break

            self._remove_cache_entry(key)

    def _get_cached(self, key):
        """Retrieve a local table and refresh its sliding expiration."""
        entry = self._cache.get(key)

        if entry is None:
            return None

        table, _, estimated_memory = entry

        # Refresh expiration and move the accessed entry to the MRU end.
        self._cache[key] = (
            table,
            time.monotonic() + self.cache_ttl,
            estimated_memory,
        )
        self._cache.move_to_end(key)

        return table

    def _cache_table(self, key, table):
        """Add a table to local memory while respecting the memory budget."""
        self._remove_cache_entry(key)

        estimated_memory = self._estimate_memory(table)

        # Do not cache a table that exceeds the entire memory budget.
        if estimated_memory > self.max_memory:
            return

        # Evict least recently used entries until enough space is available.
        while self._cache and (self._cache_memory + estimated_memory > self.max_memory):
            self._remove_cache_entry(next(iter(self._cache)))

        self._cache[key] = (
            table,
            time.monotonic() + self.cache_ttl,
            estimated_memory,
        )
        self._cache_memory += estimated_memory

    # ---------------------------------------------------------------------
    # Redis key helpers
    # ---------------------------------------------------------------------

    @staticmethod
    def _active_ids_key(username, table_type):
        """Build the Redis key used to store active table IDs."""
        return f"finance:{username}:active_ids:{table_type}"

    @staticmethod
    def _table_key(username, table_type, table_id):
        """Build the Redis key used to store a serialized logical table."""
        return f"finance:{username}:table:{table_type}:{table_id}"

    # ---------------------------------------------------------------------
    # Table retrieval
    # ---------------------------------------------------------------------

    def _get_active_ids(self, username, table_type):
        """Retrieve active table IDs from Redis."""
        value = self.redis.get(
            self._active_ids_key(username, table_type)
        )

        return json.loads(value) if value else []

    def _get_tables_from_local_cache(self, username, table_type, table_ids):
        """Retrieve locally cached tables and identify missing IDs."""
        tables = {}
        missing_ids = []

        # Remove expired tables once before checking the requested IDs.
        self._evict_expired()

        for table_id in table_ids:
            key = (username, table_type, table_id)
            table = self._get_cached(key)

            if table is not None:
                tables[table_id] = table
            else:
                missing_ids.append(table_id)

        return tables, missing_ids

    def _get_tables_from_redis_cache(self, username, table_type, table_ids):
        """Retrieve multiple serialized tables from Redis."""
        if not table_ids:
            return {}

        keys = [
            self._table_key(username, table_type, table_id)
            for table_id in table_ids
        ]

        serialized_tables = self.redis.mget(keys)
        tables = {}

        for table_id, serialized in zip(table_ids, serialized_tables):
            if serialized is None:
                continue

            tables[table_id] = LogicalTable(serialized)

        return tables

    def _get_tables(self, username, table_type, table_ids=None):
        """Retrieve requested active tables from local memory and Redis."""
        active_ids = self._get_active_ids(username, table_type)

        # Retrieve all active tables when no specific IDs are supplied.
        requested_ids = active_ids if table_ids is None else table_ids

        # Only retrieve tables that are currently active.
        active_ids = set(active_ids)
        requested_ids = list(dict.fromkeys(
            table_id for table_id in requested_ids
            if table_id in active_ids
        ))

        # Retrieve locally cached tables and identify cache misses.
        tables, missing_ids = self._get_tables_from_local_cache(
            username,
            table_type,
            requested_ids,
        )

        # Retrieve missing tables from Redis.
        redis_tables = self._get_tables_from_redis_cache(
            username,
            table_type,
            missing_ids,
        )

        # Add Redis results to local memory and the final result.
        for table_id, table in redis_tables.items():
            self._cache_table(
                (username, table_type, table_id),
                table,
            )

        tables.update(redis_tables)

        return tables

    # ---------------------------------------------------------------------
    # Table storage
    # ---------------------------------------------------------------------

    def _set_tables(self, username, table_type, tables):
        """Store tables in Redis and application memory."""
        redis_values = {}
        table_ids = []

        # Remove expired tables once before caching the batch.
        self._evict_expired()

        # Prepare Redis values, cache each table locally and collect its ID.
        for table in tables:
            table_id = table.id
            table_ids.append(table_id)

            redis_values[
                self._table_key(username, table_type, table_id)
            ] = table.serialized

            self._cache_table(
                (username, table_type, table_id),
                table,
            )

        # Store all serialized tables in Redis.
        if not self.redis.set_many(redis_values):
            raise RuntimeError("Failed to store logical tables in Redis.")

        # Publish the complete active-ID list after storing all tables.
        if not self.redis.set_json(self._active_ids_key(username, table_type), table_ids):
            raise RuntimeError("Failed to publish active logical table IDs.")

    # ---------------------------------------------------------------------
    # Public methods
    # ---------------------------------------------------------------------

    def set_tables(self, username, table_type, tables):
        """Store tables in Redis and application memory."""
        if table_type not in self.table_types:
            raise ValueError(f"Invalid table type: {table_type}")

        with self._lock:
            self._set_tables(username, table_type, tables)

    def get_tables(self, username, table_type, table_ids=None):
        """Return requested active tables as a dictionary keyed by table ID."""
        if table_type not in self.table_types:
            raise ValueError(f"Invalid table type: {table_type}")

        with self._lock:
            return self._get_tables(username, table_type, table_ids)

    def clear_local_cache(self, username):
        """Remove this user's cached objects from application memory."""
        with self._lock:
            keys = [
                key for key in self._cache
                if key[0] == username
            ]

            for key in keys:
                self._remove_cache_entry(key)
