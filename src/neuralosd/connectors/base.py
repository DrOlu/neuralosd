"""Connector SDK (3.11.17) — one contract for every system.

A connector is the narrow waist between a probe and a system: `read`, `write`,
`undo`, `preflight`. Every method takes the role's data identity, so the bridge
is not forced to use one shared credential. The registry is a closed list of the
connectors an instance has enabled — nothing is discovered at runtime.
"""
from typing import Any, Dict, List, Optional


class ConnectorError(Exception):
    """A connector could not complete its named operation."""


class Connector:
    name = ""
    kind = ""

    def __init__(self, rate: Optional[float] = None,
                 burst: Optional[int] = None):
        self.rate = rate
        self.burst = burst

    def read(self, action: str, args: Dict[str, Any],
             identity: Optional[Dict[str, Any]] = None) -> Any:
        raise NotImplementedError

    def write(self, action: str, args: Dict[str, Any],
              identity: Optional[Dict[str, Any]] = None,
              idempotency_key: Optional[str] = None) -> Any:
        raise NotImplementedError

    def undo(self, action: str, args: Dict[str, Any],
             identity: Optional[Dict[str, Any]] = None) -> Any:
        raise NotImplementedError

    def preflight(self, action: str, args: Dict[str, Any],
                 identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return {"ok": True, "checks": []}

    def manifest(self) -> Dict[str, Any]:
        return {"name": self.name, "kind": self.kind,
                "rate": self.rate, "burst": self.burst}


class Registry:
    def __init__(self):
        self._items: Dict[str, Connector] = {}

    def register(self, connector: Connector) -> None:
        if not connector.name:
            raise ConnectorError("a connector needs a name")
        self._items[connector.name] = connector

    def get(self, name: str) -> Optional[Connector]:
        return self._items.get(name)

    def names(self) -> List[str]:
        return sorted(self._items)

    def manifest(self) -> List[Dict[str, Any]]:
        return [c.manifest() for _, c in sorted(self._items.items())]


registry = Registry()
