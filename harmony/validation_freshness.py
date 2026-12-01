"""Declared inputs to one validation check; no commands, provisioning or secret output."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

MAX_FILE_BYTES = 16 * 1024 * 1024


def shape(value):
    if not isinstance(value, dict) or set(value) - {"environment", "files", "external"}:
        raise ValueError("freshness accepts environment, files and external")
    for key in ("environment", "files"):
        items = value.get(key, [])
        if not isinstance(items, list) or len(items) > 32 or any(not isinstance(x, str) for x in items):
            raise ValueError("freshness input lists must contain at most 32 names")
        if len(set(items)) != len(items):
            raise ValueError("freshness input names must be unique")
        for item in items:
            if key == "environment":
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", item):
                    raise ValueError("freshness environment inputs must be variable names, not values")
            else:
                path_shape(item)
    external = value.get("external", {"mode": "none"})
    if not isinstance(external, dict) or external.get("mode") not in ("none", "mutable", "snapshot", "historical"):
        raise ValueError("freshness external mode must be none, mutable, snapshot or historical")
    pinned = external["mode"] in ("snapshot", "historical")
    if set(external) != ({"mode", "identity_file"} if pinned else {"mode"}):
        raise ValueError("snapshot/historical freshness requires exactly mode and identity_file")
    if pinned:
        path_shape(external["identity_file"])


def path_shape(value):
    if (not isinstance(value, str) or not value or "\x00" in value
            or Path(value).is_absolute() or ".." in Path(value).parts or value == "."):
        raise ValueError("freshness files must be explicit repository-relative file paths without traversal")


def observe(root, declaration, environment):
    """Only a digest leaves this function. Absent/unreadable files prove no identity.

    An identity_file is the approved manifest selecting an immutable fixture or a
    dated historical measurement, not a claim that a mutable database is unchanged.
    """
    root = Path(root).resolve()
    mode = declaration.get("external", {}).get("mode", "none")
    inputs = {"environment": {name: environment.get(name) for name in declaration.get("environment", [])},
              "files": {}, "external": mode}
    files = list(declaration.get("files", []))
    identity_file = declaration.get("external", {}).get("identity_file")
    if identity_file:
        files.append(identity_file)
    try:
        for name in files:
            path = (root / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise OSError("unavailable input")
            with path.open("rb") as source:
                data = source.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES or (name == identity_file and not data.strip()):
                raise OSError("unavailable identity")
            inputs["files"][name] = hashlib.sha256(data).hexdigest()
    except (OSError, ValueError):
        return {"identity": None, "reusable": False, "external": mode}
    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    return {"identity": digest, "reusable": mode != "mutable", "external": mode}
