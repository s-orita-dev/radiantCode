import hashlib
import json
import logging
import os
import time
from pathlib import Path
from uuid import uuid4

log = logging.getLogger(__name__)


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


class Store:
    def __init__(self, directory: Path, ttl_hours: float = 72):
        self.directory = directory
        self.ttl = ttl_hours * 3600

    def path(self, key: str) -> Path:
        if len(key) != 64 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError("invalid cache key")
        return self.directory / f"{key}.json"

    def load(self, key: str) -> dict | None:
        path = self.path(key)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - value["created_at"] > self.ttl:
                return None
            if (
                not isinstance(value["covered_until"], int)
                or value["covered_until"] < 1
                or not isinstance(value["summary"], str)
                or not isinstance(value["prefix_hash"], str)
            ):
                return None
            return value
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self, key: str, covered: int, messages: list, summary: str):
        self.directory.mkdir(parents=True, exist_ok=True)
        value = {
            "created_at": time.time(),
            "covered_until": covered,
            "prefix_hash": digest(messages[:covered]),
            "summary": summary,
        }
        temp = self.directory / f".{key}.{uuid4().hex}.tmp"
        try:
            temp.write_text(canonical(value), encoding="utf-8")
            os.replace(temp, self.path(key))
        finally:
            temp.unlink(missing_ok=True)
        return value

    def cleanup(self):
        for path in self.directory.glob("*.json"):
            if time.time() - path.stat().st_mtime > self.ttl:
                path.unlink(missing_ok=True)
