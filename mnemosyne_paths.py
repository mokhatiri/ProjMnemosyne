"""Where every layer reads and writes: one storage root, optionally per workspace.

A *workspace* is a self-contained corpus (papers, extractions, vectors, graph,
judgements, insights, answers) for ONE research question. Mixing questions in
one corpus is what made the first analyst useless: it compared papers that had
nothing to do with each other.

The root is resolved here, as an absolute path, in this order:

    1. ``with use("kb-notes"):``    the block's workspace (what MCP calls use)
    2. MNEMOSYNE_STORAGE=<path>     explicit root
    3. MNEMOSYNE_WORKSPACE=<name>   <repo>/storage/workspaces/<name>
    4. (nothing)                    <repo>/storage, the original corpus

Layer Configs call ``storage_root()`` when they are built, so they follow the
active workspace. ``use`` is a context variable rather than an environment
change: two calls for two questions cannot see each other's workspace.
"""

import contextlib
import contextvars
import os
import re

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
_NAME_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_active: contextvars.ContextVar = contextvars.ContextVar("mnemosyne_workspace", default=None)


def _base() -> str:
    explicit = os.environ.get("MNEMOSYNE_STORAGE")
    return os.path.abspath(explicit) if explicit else os.path.join(REPO_ROOT, "storage")


def storage_root() -> str:
    active = _active.get()
    if active is not None:
        return workspace_path(active)
    ws = os.environ.get("MNEMOSYNE_WORKSPACE")
    if ws and not os.environ.get("MNEMOSYNE_STORAGE"):
        return workspace_path(ws)
    return _base()


def workspace_path(name: str) -> str:
    if name == "default":
        return _base()
    if not _NAME_OK.match(name or ""):
        raise ValueError(f"workspace name {name!r}: use lowercase letters, digits, '-' or '_'")
    return os.path.join(_base(), "workspaces", name)


@contextlib.contextmanager
def use(name: str):
    """Make ``name`` the active workspace inside the block."""
    workspace_path(name)                      # validates before switching
    token = _active.set(name)
    try:
        yield storage_root()
    finally:
        _active.reset(token)


def current_workspace() -> str:
    """Human label for the active storage root."""
    if _active.get() is not None:
        return _active.get()
    if os.environ.get("MNEMOSYNE_STORAGE"):
        return f"custom:{storage_root()}"
    return os.environ.get("MNEMOSYNE_WORKSPACE") or "default"


def list_workspaces() -> list:
    base = os.path.join(_base(), "workspaces")
    names = sorted(d for d in os.listdir(base)
                   if os.path.isdir(os.path.join(base, d))) if os.path.isdir(base) else []
    return ["default"] + names
