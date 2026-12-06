"""A small JSON key/value store on SQLite. Every module gets its own namespace."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        self._db.execute("CREATE TABLE IF NOT EXISTS kv (ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, "
                         "PRIMARY KEY (ns, key))")
        self._db.commit()

    def get(self, ns: str, key, default=None):
        row = self._db.execute("SELECT value FROM kv WHERE ns = ? AND key = ?", (ns, str(key))).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, ns: str, key, value) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO kv (ns, key, value) VALUES (?, ?, ?)",
                             (ns, str(key), json.dumps(value)))
            self._db.commit()

    def delete(self, ns: str, key) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM kv WHERE ns = ? AND key = ?", (ns, str(key)))
            self._db.commit()
            return cur.rowcount > 0

    def items(self, ns: str) -> dict:
        return {k: json.loads(v) for k, v in self._db.execute("SELECT key, value FROM kv WHERE ns = ?", (ns,))}

    def clear(self, ns: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM kv WHERE ns = ?", (ns,))
            self._db.commit()

    def ns(self, name: str) -> "Namespace":
        return Namespace(self, name)

    def close(self) -> None:
        self._db.close()


class Namespace:
    def __init__(self, store: Store, name: str):
        self.store, self.name = store, name

    def get(self, key, default=None):
        return self.store.get(self.name, key, default)

    def set(self, key, value) -> None:
        self.store.set(self.name, key, value)

    def delete(self, key) -> bool:
        return self.store.delete(self.name, key)

    def items(self) -> dict:
        return self.store.items(self.name)

    def clear(self) -> None:
        self.store.clear(self.name)

    def update(self, key, fn, default=None):
        """Read, change with fn(value) -> new value, write back. Returns the new value."""
        value = fn(self.get(key, default))
        self.set(key, value)
        return value
