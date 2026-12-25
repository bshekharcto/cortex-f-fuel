"""Vercel & Uvicorn FastAPI entrypoint for Cortex-F | Fuel & Fleet Intelligence."""
import importlib.util
from pathlib import Path

_SERVER_PATH = Path(__file__).resolve().parent.parent / "cortex-f-dashboard" / "server.py"
_SPEC = importlib.util.spec_from_file_location("cortex_f_server", str(_SERVER_PATH))
_MOD = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(_MOD)

# Export the full Cortex-F FastAPI app (/, /login, /tv, /favicon.svg, /api/cortex/*, /health)
app = _MOD.app
