import json
from typing import Any

import redis

from app.services.apploadconfig import config


class RedisService:
    """Provides Redis operations for strings, binary data and JSON."""

    def __init__(self):
        """Initialize the Redis connection and default TTL."""
        redis_config = config["redis"]

        connection = {
            "host": redis_config["host"],
            "port": redis_config["port"],
            "db": redis_config["db"],
            "password": redis_config.get("password"),
        }

        self.client = redis.Redis(**connection)
        self.default_ttl = redis_config["default_ttl"]

    def ping(self) -> bool:
        """Check whether Redis is reachable."""
        return self.client.ping()

    def set(self, key: str, value: Any, ttl: int | None = None) -> bool:
        """Store a value with the specified TTL or the default TTL."""
        ttl = self.default_ttl if ttl is None else ttl
        return self.client.set(key, value, ex=ttl)

    def get(self, key: str) -> str | None:
        """Retrieve a string value by key."""
        value = self.client.get(key)

        if value is None:
            return None

        return value.decode("utf-8")

    def set_bytes(self, key: str, value: bytes, ttl: int | None = None) -> bool:
        """Store binary data, such as an uploaded PDF."""
        ttl = self.default_ttl if ttl is None else ttl
        return self.client.set(key, value, ex=ttl)

    def get_bytes(self, key: str) -> bytes | None:
        """Retrieve binary data without decoding it."""
        return self.client.get(key)

    def delete(self, key: str) -> int:
        """Delete a key and return the number of keys removed."""
        return self.client.delete(key)

    def set_json(self, key: str, value: Any, ttl: int | None = None) -> bool:
        """Serialize and store a Python value as JSON."""
        return self.set(key, json.dumps(value), ttl)

    def get_json(self, key: str) -> Any | None:
        """Retrieve and deserialize a JSON value."""
        value = self.get(key)

        if value is None:
            return None

        return json.loads(value)

    def search_keys(self, pattern: str = "*") -> list[str]:
        """Find keys matching a pattern using Redis SCAN."""
        # SCAN avoids the blocking behavior of Redis KEYS.
        return [key.decode("utf-8") for key in self.client.scan_iter(match=pattern)]

    def delete_pattern(self, pattern: str) -> int:
        """Delete all keys matching a pattern and return the number removed."""
        keys = self.search_keys(pattern)
        return self.client.delete(*keys) if keys else 0

    def info(self) -> dict[str, Any]:
        """Retrieve Redis server information."""
        return self.client.info()

    def exists(self, key: str) -> bool:
        """Check whether a Redis key exists."""
        return bool(self.client.exists(key))

    def mget(self, keys: list[str]) -> list[str | None]:
        """Retrieve multiple string values in a single Redis operation."""
        values = self.client.mget(keys)
        return [
            value.decode("utf-8") if value is not None else None
            for value in values
        ]

    def set_many(self, values: dict[str, Any], ttl: int | None = None) -> bool:
        """Store multiple values using a Redis pipeline with the specified or default TTL."""
        if not values:
            return True

        ttl = self.default_ttl if ttl is None else ttl

        with self.client.pipeline(transaction=False) as pipeline:
            for key, value in values.items():
                pipeline.set(key, value, ex=ttl)

            results = pipeline.execute()

        return all(results)
