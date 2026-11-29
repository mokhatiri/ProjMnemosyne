"""Where every layer reads and writes: one storage root, optionally per workspace.

Until Nov 2026 each layer's Config hard-coded ``"./storage"``, which (a) only
worked when the process was started from the repo root -- an MCP client such as
Claude Code spawns the server from wherever *it* runs -- and (b) forced every
research question into one shared corpus (LLM-reasoning papers).

Now the root is resolved once, here, as an absolute path:

    MNEMOSYNE_STORAGE=<path>      explicit root (wins over everything)
    MNEMOSYNE_WORKSPACE=<name>    <repo>/storage/workspaces/<name>
    (neither)                     <repo>/storage   (the original corpus)

A workspace is a self-contained corpus (metadata, extractions, vectors, graph,
insights) for one research question, e.g. ``decision-trees`` for the MurTree +
RIR project. Configs call ``storage_root()`` when they are built, so switching
workspace inside a long-lived process (the MCP server's ``use_workspace`` tool)
only needs the env var changed and the layer caches reset.
"""

import os
import re

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def storage_root() -> str:
    explicit = os.environ.get("MNEMOSYNE_STORAGE")
    if explicit:
        return os.path.abspath(explicit)
    ws = os.environ.get("MNEMOSYNE_WORKSPACE")
    if ws:
        return workspace_path(ws)
    return os.path.join(REPO_ROOT, "storage")


def workspace_path(name: str) -> str:
    if not _NAME_OK.match(name):
        raise ValueError(f"workspace name {name!r}: use lowercase letters, digits, '-' or '_'")
    return os.path.join(REPO_ROOT, "storage", "workspaces", name)


def current_workspace() -> str:
    """Human label for the active storage root."""
    if os.environ.get("MNEMOSYNE_STORAGE"):
        return f"custom:{storage_root()}"
    return os.environ.get("MNEMOSYNE_WORKSPACE") or "default"


def list_workspaces() -> list:
    base = os.path.join(REPO_ROOT, "storage", "workspaces")
    names = sorted(d for d in os.listdir(base)
                   if os.path.isdir(os.path.join(base, d))) if os.path.isdir(base) else []
    return ["default"] + names
