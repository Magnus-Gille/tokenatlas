"""Small, local-only usage profile configuration for report labels.

The profile file contains display preferences only.  It is deliberately kept
next to the history database, written atomically, and never reads credentials
or provider files.
"""
from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path


KNOWN_LOCAL_PROVIDERS = frozenset({"ollama", "llama-swap", "lmstudio", "vllm", "local"})
KNOWN_PLAN_NAMES = frozenset({"free", "plus", "pro", "prolite", "team", "enterprise", "max", "max-5x", "max-20x"})
CLIENTS = {
    "claude_cli": "Claude CLI",
    "claude_desktop": "Claude Desktop",
    "claude_sdk": "Claude SDK",
    "local_agent": "Local agent",
    "codex_cli": "Codex CLI",
    "codex_app": "Codex App",
    "codex_exec": "Codex exec",
    "codex_work": "Codex Work",
    "pi": "Pi",
    "opencode": "OpenCode",
    "antigravity_app": "Antigravity App",
    "antigravity_cli": "Antigravity CLI",
    "antigravity_ide": "Antigravity IDE",
    "antigravity_web": "Antigravity Web",
    "antigravity_sdk": "Antigravity SDK",
    "antigravity": "Antigravity",
    "local": "Local provider",
    "unknown": "Unknown client",
}


def path_for(db_path: str | os.PathLike[str]) -> Path:
    return Path(db_path).expanduser().with_name("usage-profile.json")


def _valid_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= 120 and all(ch.isprintable() and ch not in "\x7f" for ch in value) else None


def _valid_project_ref(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= 512 and all(ch.isprintable() and ch not in "\x7f" for ch in value) else None


def _clean(data: object) -> dict:
    if not isinstance(data, dict):
        return {"plans": {}, "plan_prices": {}, "credits": {}, "local_providers": [], "project_aliases": {}}
    plans = data.get("plans") if isinstance(data.get("plans"), dict) else {}
    local = data.get("local_providers") if isinstance(data.get("local_providers"), list) else []
    plans = {h: _valid_name(v) for h, v in plans.items() if h in ("claude", "codex", "antigravity") and _valid_name(v)}
    local = sorted({_valid_name(v) for v in local if _valid_name(v)})
    prices = data.get("plan_prices") if isinstance(data.get("plan_prices"), dict) else {}
    prices = {h: float(v) for h, v in prices.items() if h in ("claude", "codex") and valid_price(v)}
    credits = data.get("credits") if isinstance(data.get("credits"), dict) else {}
    credits = {h: {"balance": float(v["balance"]), "entered_at": v["entered_at"]} for h, v in credits.items()
               if h == "codex" and isinstance(v, dict) and valid_balance(v.get("balance")) and _aware_iso(v.get("entered_at"))}
    raw_aliases = data.get("project_aliases") if isinstance(data.get("project_aliases"), dict) else {}
    project_aliases = {}
    for k, v in raw_aliases.items():
        ks, vs = _valid_project_ref(k), _valid_project_ref(v)
        if ks and vs and ks != vs:
            project_aliases[ks] = vs
    return {"plans": plans, "plan_prices": prices, "credits": credits, "local_providers": local, "project_aliases": project_aliases}


def _aware_iso(value: object) -> bool:
    from datetime import datetime
    try:
        return isinstance(value, str) and len(value) <= 40 and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def valid_balance(value: object) -> bool:
    """A manually entered credits balance: a finite number from 0 to 10 million (bool is not a number here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and 0 <= value <= 10_000_000


def valid_price(value: object) -> bool:
    """A monthly plan price in USD: a finite number, above 0 and at most 100000 (bool is not a number here)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and 0 < value <= 100000


def load(db_path: str | os.PathLike[str]) -> dict:
    path = path_for(db_path)
    try:
        st = path.lstat()
        owner_bad = os.name != "nt" and st.st_uid != os.getuid()
        mode_bad = os.name != "nt" and st.st_mode & 0o077
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or owner_bad or mode_bad:
            return {"plans": {}, "plan_prices": {}, "credits": {}, "local_providers": []}
        return _clean(json.loads(path.read_text(encoding="utf-8")))
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return {"plans": {}, "plan_prices": {}, "credits": {}, "local_providers": []}


def save(db_path: str | os.PathLike[str], data: object) -> dict:
    path = path_for(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        try:
            st = path.lstat()
            owner_bad = os.name != "nt" and st.st_uid != os.getuid()
            mode_bad = os.name != "nt" and st.st_mode & 0o077
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or owner_bad or mode_bad:
                raise ValueError(f"refusing to replace unsafe usage profile {path}")
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or ("plans" in raw and not isinstance(raw["plans"], dict)) or ("local_providers" in raw and not isinstance(raw["local_providers"], list)) or ("plan_prices" in raw and not isinstance(raw["plan_prices"], dict)) or ("credits" in raw and not isinstance(raw["credits"], dict)):
                raise ValueError(f"refusing to replace malformed usage profile {path}")
        except ValueError:
            raise
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"refusing to replace unreadable usage profile {path}: {exc}") from exc
    clean = _clean(data)
    fd, temporary = tempfile.mkstemp(prefix=".usage-profile-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(clean, stream, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return clean


def client_key(harness: object, origin: object) -> str:
    if harness == "claude":
        return {"cli": "claude_cli", "claude-desktop": "claude_desktop", "sdk-cli": "claude_sdk", "sdk-py": "claude_sdk", "sdk-ts": "claude_sdk",
                "local-agent": "local_agent", "local_agent": "local_agent"}.get(origin, "unknown")
    if harness == "codex":
        if origin in ("codex_exec",):
            return "codex_exec"
        if origin in ("Codex Desktop", "codex_work_desktop"):
            return "codex_work" if origin == "codex_work_desktop" else "codex_app"
        if origin in ("codex-tui", "codex_cli_rs", "cli"):
            return "codex_cli"
        return "unknown"
    if harness == "pi":
        return "pi"
    if harness == "opencode":
        return "opencode"
    if harness == "antigravity":
        return {
            "antigravity-app": "antigravity_app",
            "antigravity-cli": "antigravity_cli",
            "antigravity-ide": "antigravity_ide",
            "antigravity-web": "antigravity_web",
            "antigravity-sdk": "antigravity_sdk",
            "antigravity": "antigravity",
        }.get(origin, "unknown")
    return "unknown"


def is_local_provider(provider: object, configured: object = ()) -> bool:
    if not isinstance(provider, str):
        return False
    name = provider.strip().lower()
    if name in KNOWN_LOCAL_PROVIDERS or name.startswith("local-"):
        return True
    return name in {str(x).strip().lower() for x in (configured or ()) if isinstance(x, str)}
