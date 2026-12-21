"""Collectors for the local coding harnesses (Claude Code, Codex, Pi, OpenCode, Antigravity).

Stateless readers over the harnesses' retained files: one normalised
AttributionRecord per model call. Reasoning tokens are a subset of output and
are never added twice. The module name is historical; the former `why` command
line is retired and only the collectors live here.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import unquote, urlsplit


CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
CODEX_SESSIONS = Path.home() / ".codex" / "sessions"
PI_SESSIONS = Path.home() / ".pi" / "agent" / "sessions"
OPENCODE_DB = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
ANTIGRAVITY_DIR = Path.home() / ".gemini" / "antigravity"
ANTIGRAVITY_CLI_DIR = Path.home() / ".gemini" / "antigravity-cli"
ANTIGRAVITY_IDE_DIR = Path.home() / ".gemini" / "antigravity-ide"
GEMINI_CLI_DIR = Path.home() / ".gemini"
# Claude desktop Cowork (macOS only): local_*/.claude/projects hold ordinary Claude Code transcripts.
# Never read the sibling audit.jsonl: it is an SDK stream copy of the same calls under other id keys.
COWORK_SESSIONS = Path.home() / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions"


class ZstdUnavailableError(OSError):
    """Raised when a compressed Codex rollout cannot be decoded locally."""


def _env_dir(var, tilde=False):
    """Absolute directory named by `var`, else None; unset, empty and (per the XDG spec) relative values mean the default."""
    value = os.environ.get(var, '')
    # Only "~" and "~/..." mean the home directory (as Pi expands them); "~user/..." stays relative, so the default,
    # on every platform (Windows' expanduser would guess a sibling of the current home).
    if tilde and (value == '~' or value.startswith(('~/', '~\\'))):
        try:
            value = str(Path.home() / value[2:])
        except (RuntimeError, KeyError):  # no home directory to expand: default
            return None
    return Path(value) if value and Path(value).is_absolute() else None


def harness_root(name):
    """(path, source) of a harness's log root, read from the environment at call time; source is 'default' or the variable."""
    for var, harness, tail, default, tilde in (
            ('CLAUDE_CONFIG_DIR', 'claude', ('projects',), CLAUDE_PROJECTS, False),
            ('CODEX_HOME', 'codex', ('sessions',), CODEX_SESSIONS, False),
            ('PI_CODING_AGENT_DIR', 'pi', ('sessions',), PI_SESSIONS, True),
            ('XDG_DATA_HOME', 'opencode', ('opencode', 'opencode.db'), OPENCODE_DB, False),
            ('ANTIGRAVITY_HOME', 'antigravity', (), ANTIGRAVITY_DIR, True),
            ('GEMINI_CLI_HOME', 'gemini', ('tmp',), GEMINI_CLI_DIR / 'tmp', True)):
        if harness == name:
            base = _env_dir(var, tilde)
            return (base.joinpath(*tail), var) if base else (default, 'default')
    raise ValueError(f'unknown harness: {name}')


def antigravity_roots() -> list[Path]:
    """All local Antigravity surface roots (App, CLI, IDE). When ANTIGRAVITY_HOME is set, only that root is scanned."""
    primary, source = harness_root('antigravity')
    if source != 'default':
        return [primary]
    # Keep default siblings aligned with primary.parent (tests may patch ANTIGRAVITY_DIR).
    if primary == ANTIGRAVITY_DIR:
        return [ANTIGRAVITY_DIR, ANTIGRAVITY_CLI_DIR, ANTIGRAVITY_IDE_DIR]
    return [primary]


def codex_session_index():
    """Codex's session index next to its sessions: CODEX_HOME/session_index.jsonl, else the default."""
    base = _env_dir('CODEX_HOME')
    return (base if base else CODEX_SESSIONS.parent) / 'session_index.jsonl'


def codex_roots() -> list[Path]:
    """Codex keeps active and archived rollouts in separate roots."""
    active = harness_root('codex')[0]
    return [active, active.parent / 'archived_sessions']


def cowork_scan() -> tuple[list[Path], list[str]]:
    """Every <org>/<acct>/local_*/.claude/projects directory plus the errors met while walking; a missing base is empty."""
    roots, errors = [], []
    def entries(path, keep):
        try:
            with os.scandir(path) as it:
                return sorted((e.path for e in it if keep(e)), key=str)
        except FileNotFoundError:
            return []
        except OSError as exc:
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
            return []
    isdir = lambda e: e.is_dir()
    level = [COWORK_SESSIONS]
    for keep in (isdir, isdir, lambda e: e.name.startswith("local_") and e.is_dir()):
        level = [child for parent in level for child in entries(parent, keep)]
    for session in level:
        projects = Path(session) / ".claude" / "projects"
        try:
            mode = os.stat(projects).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue  # a session without transcripts
        except OSError as exc:
            errors.append(f"{projects}: {type(exc).__name__}: {exc}")
            continue
        if stat.S_ISDIR(mode):
            roots.append(projects)
        else:
            errors.append(f"{projects}: not a directory")
    return sorted(roots), errors


def cowork_roots() -> list[Path]:
    """Every <org>/<acct>/local_*/.claude/projects directory; a missing base is simply empty."""
    return cowork_scan()[0]


@dataclass(frozen=True)
class AttributionRecord:
    harness: str
    provider: str
    timestamp: datetime
    session_id: str
    call_id: str
    model: str
    effort: str
    project: str
    entrypoint: str
    thread_kind: str
    agent: str
    fresh_input: int
    cache_read: int
    cache_write: int
    output: int
    reasoning: int
    project_id: str = ""
    cwd: str | None = None
    turn_id: str | None = None
    turn_confidence: str = "absent"
    parent_session_id: str | None = None
    harness_version: str | None = None
    session_started_at: datetime | None = None
    raw_usage: dict = field(default_factory=dict)
    id_synthetic: bool = False
    output_final: bool | None = None
    tariff: dict | None = None
    quota: dict | None = None
    flags: list | None = None  # sorted short labels observed on the request, e.g. ['interrupted']; None when none
    # Provider-reported environmental accounting.  This is deliberately kept
    # separate from token usage: an estimate must never be inferred from the
    # TokenAtlas proxy counters.
    environment: dict | None = None
    environment_observed_at: datetime | None = None

    @property
    def total_tokens(self) -> int:
        return self.fresh_input + self.cache_read + self.cache_write + self.output


def parse_iso_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (OverflowError, TypeError, ValueError):
        return 0


def _mapping(value: object) -> dict:
    return value if isinstance(value, dict) else {}


_ENVIRONMENT_TOP_FIELDS = frozenset({
    "co2e_grams", "energy_kwh", "operational", "embodied", "grid",
    "methodology", "methodology_version",
})
_ENVIRONMENT_OUTPUT_FIELDS = _ENVIRONMENT_TOP_FIELDS | {"source"}


def _environment_number(value: object) -> int | float | None:
    """Return a finite, non-negative JSON number, excluding booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        try:
            representable = float(value)
        except OverflowError:
            return None
        return value if value >= 0 and math.isfinite(representable) else None
    return value if math.isfinite(value) and value >= 0 else None


def _environment_text(value: object, limit: int = 256) -> str | None:
    if not isinstance(value, str) or not value or len(value) > limit or not value.isprintable():
        return None
    return value


def clean_environment(value: object, provider: object = "berget") -> dict | None:
    """Sanitize Berget's published ``usage.emissions`` response shape.

    The returned object is intentionally exact and complete.  Unknown keys,
    non-finite/negative numbers, missing nested fields, and providers other
    than Berget are rejected so partial or guessed accounting cannot enter the
    durable history.
    """
    if not isinstance(provider, str) or provider.casefold() != "berget" or not isinstance(value, dict):
        return None
    if not set(value) <= _ENVIRONMENT_OUTPUT_FIELDS or set(value) < _ENVIRONMENT_TOP_FIELDS:
        return None
    if "source" in value and value.get("source") != "provider_reported_estimate":
        return None
    result: dict = {}
    for key in ("co2e_grams", "energy_kwh"):
        number = _environment_number(value.get(key))
        if number is None:
            return None
        result[key] = number
    operational = value.get("operational")
    if not isinstance(operational, dict) or set(operational) != {"co2e_grams", "energy_kwh"}:
        return None
    result["operational"] = {}
    for key in ("co2e_grams", "energy_kwh"):
        number = _environment_number(operational.get(key))
        if number is None:
            return None
        result["operational"][key] = number
    embodied = value.get("embodied")
    if not isinstance(embodied, dict) or set(embodied) != {"co2e_grams"}:
        return None
    embodied_co2e = _environment_number(embodied.get("co2e_grams"))
    if embodied_co2e is None:
        return None
    result["embodied"] = {"co2e_grams": embodied_co2e}
    grid = value.get("grid")
    if not isinstance(grid, dict) or set(grid) != {"region", "carbon_intensity_gco2e_per_kwh"}:
        return None
    region = _environment_text(grid.get("region"))
    intensity = _environment_number(grid.get("carbon_intensity_gco2e_per_kwh"))
    if region is None or intensity is None:
        return None
    result["grid"] = {"region": region, "carbon_intensity_gco2e_per_kwh": intensity}
    methodology = _environment_text(value.get("methodology"))
    methodology_version = _environment_text(value.get("methodology_version"))
    if methodology is None or methodology_version is None:
        return None
    result["methodology"] = methodology
    result["methodology_version"] = methodology_version
    # Upstream rounds CO₂e components to six decimals before adding them.
    # Permit that rounding while rejecting internally contradictory totals.
    co2_parts = result["operational"]["co2e_grams"] + result["embodied"]["co2e_grams"]
    if _environment_number(co2_parts) is None:
        return None
    if abs(result["co2e_grams"] - co2_parts) > max(0.000003, result["co2e_grams"] * 0.001):
        return None
    if abs(result["energy_kwh"] - result["operational"]["energy_kwh"]) > max(0.000000001, result["energy_kwh"] * 0.001):
        return None
    result["source"] = "provider_reported_estimate"
    return result


# These are the usage fields observed in supported harness stores. Raw
# usage is deliberately narrower than the source row: prompt text, tool
# arguments, and arbitrary nested metadata must never enter the durable record.
_USAGE_NUMERIC_FIELDS = frozenset({
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "reasoning_output_tokens",
    "total_input_tokens",
    "total_output_tokens",
    "total_tokens",
    "input",
    "output",
    "reasoning",
    "cacheRead",
    "cacheWrite",
    "totalTokens",
})
_CACHE_CREATION_FIELDS = frozenset({
    "ephemeral_5m_input_tokens",
    "ephemeral_1h_input_tokens",
})


def _numeric_token(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    return value if math.isfinite(value) and value >= 0 else None


def _sanitize_usage(value: object) -> dict | None:
    """Keep token counters and the small amount of usage metadata we expose."""
    if not isinstance(value, dict):
        return None
    result: dict = {}
    for key, item in value.items():
        if key in _USAGE_NUMERIC_FIELDS:
            numeric = _numeric_token(item)
            result[key] = numeric
        elif key == "cache_creation" and isinstance(item, dict):
            nested = {
                nested_key: numeric
                for nested_key, nested_value in item.items()
                if nested_key in _CACHE_CREATION_FIELDS
                and (numeric := _numeric_token(nested_value)) is not None
            }
            if nested or item:
                result[key] = {
                    nested_key: (
                        _numeric_token(nested_value)
                        if nested_key in _CACHE_CREATION_FIELDS
                        else None
                    )
                    for nested_key, nested_value in item.items()
                    if nested_key in _CACHE_CREATION_FIELDS
                }
        elif key == "output_tokens_details" and isinstance(item, dict):
            thinking = _numeric_token(item.get("thinking_tokens"))
            if "thinking_tokens" in item:
                result[key] = {"thinking_tokens": thinking}
        elif key == "cache" and isinstance(item, dict):
            result[key] = {
                nested_key: _numeric_token(nested_value)
                for nested_key, nested_value in item.items()
                if nested_key in {"read", "write"}
            }
        elif key == "iterations":
            if item is None:
                result[key] = None
            elif isinstance(item, list):
                result[key] = [_sanitize_iteration(entry) or {} for entry in item]
            else:
                # Preserve invalid structure as an invalid, content-free entry.
                # Dropping it would incorrectly make iteration coverage complete.
                result[key] = [{}]
    return result


def _sanitize_iteration(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    result = _sanitize_usage(value) or {}
    # These identify the billing/model variant without retaining arbitrary
    # iteration text.  All other strings are intentionally discarded.
    for key in ("type", "model"):
        if (text := _meta_text(value.get(key))) is not None:
            result[key] = text
    return result


def _iteration_layout_compatible(a: list, b: list) -> bool:
    return all(
        all(left.get(key) == right.get(key) for key in ("type", "model"))
        for left, right in zip(a, b)
    )


def _merge_sanitized_usage(existing: dict, incoming: dict) -> dict:
    """Merge counter maxima without inventing iteration roles or models.

    Retain original sanitized iteration snapshots: positions are not identities
    when a provider inserts or reorders internal calls.
    """
    merged = dict(existing)
    for key, value in incoming.items():
        if key in ("iterations", "iteration_snapshots"):
            continue
        prior = merged.get(key)
        if isinstance(value, dict) and isinstance(prior, dict):
            merged[key] = _merge_sanitized_usage(prior, value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            merged[key] = max(prior, value) if isinstance(prior, (int, float)) else value
        elif prior is None:
            merged[key] = value
        elif isinstance(prior, str) and isinstance(value, str):
            merged[key] = max(prior, value)
    snapshots = []
    for raw in (existing, incoming):
        snapshots.extend(raw.get("iteration_snapshots", []))
        if "iteration_snapshots" not in raw and isinstance(raw.get("iterations"), list):
            snapshots.append(raw["iterations"])
    if snapshots:
        unique = {json.dumps(x, sort_keys=True): x for x in snapshots}
        merged["iteration_snapshots"] = [unique[k] for k in sorted(unique)]
        # Derive a deterministic representative from original snapshots only.
        # Its maxima must never re-enter the raw evidence on a later refresh.
        template = max(snapshots, key=lambda x: (len(x), json.dumps(x, sort_keys=True)))
        iterations = [{} for _ in template]
        for snapshot in merged["iteration_snapshots"]:
            if _iteration_layout_compatible(template, snapshot):
                for i, entry in enumerate(snapshot):
                    iterations[i] = _merge_sanitized_usage(iterations[i], entry)
        merged["iterations"] = iterations
    elif "iterations" in incoming and "iterations" not in merged:
        merged["iterations"] = incoming["iterations"]
    return merged


def _raw_usage_requires_record(raw_usage: dict, required: tuple = ()) -> bool:
    """Keep observations whose normalized legacy totals cannot represent them."""
    if any(key not in raw_usage for key in required):
        return True
    for key, value in raw_usage.items():
        if value is None:
            return True
        if key == "iterations" and isinstance(value, list) and value:
            return True
        if isinstance(value, dict) and _raw_usage_requires_record(value):
            return True
    return False


def _stable_hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def _project_name(cwd: object, fallback: str = "unknown") -> str:
    if not isinstance(cwd, str) or not cwd:
        return fallback
    path = Path(cwd)
    return path.name or str(path)


def _claude_project_fallback(path: Path, root: Path) -> str:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return "unknown"
    return relative.parts[0] if len(relative.parts) > 1 else "unknown"


def _claude_project_id(path: Path, root: Path) -> str:
    fallback = _claude_project_fallback(path, root)
    return f"claude:{fallback}" if fallback != "unknown" else "claude:unknown"


def _paths_for(root: Path, pattern: str, start: datetime, paths: list[Path] | None) -> list[Path]:
    if paths is not None:
        return sorted(Path(path) for path in paths)
    return _recent_files(root, pattern, start)


ZSTD_INSTALL_HINT = ("install the optional extra (pip install 'tokenatlas[zstd]', pipx inject tokenatlas zstandard, "
                     "or uv tool install 'tokenatlas[zstd]') or provide the zstd binary on PATH")


def _check_zstd_frames(path: Path, zstd) -> None:
    """Walk the frame and block headers of a .zst file without decompressing: it must hold whole frames only.

    zstandard's stream reader returns a silent prefix for an empty or truncated file, unlike `zstd -d`.
    """
    def bad(why_: str):
        return OSError(f"cannot read compressed rollout {path}: {why_}")
    with path.open("rb") as fh:
        size = fh.seek(0, 2)
        pos = frames = 0
        while pos < size:
            fh.seek(pos)
            head = fh.read(18)
            magic = int.from_bytes(head[:4], "little")
            if 0x184D2A50 <= magic <= 0x184D2A5F:  # skippable frame: magic, length, payload
                if len(head) < 8 or pos + 8 + int.from_bytes(head[4:8], "little") > size:
                    raise bad("truncated zstd skippable frame")
                pos += 8 + int.from_bytes(head[4:8], "little")
                frames += 1
                continue
            if magic != 0xFD2FB528:
                raise bad("not a zstd frame")
            try:
                pos += zstd.frame_header_size(head)
            except zstd.ZstdError as exc:
                raise bad(f"truncated or invalid zstd frame header: {exc}") from exc
            while True:
                fh.seek(pos)
                block = fh.read(3)
                if len(block) < 3:
                    raise bad("truncated zstd frame")
                value = int.from_bytes(block, "little")
                kind = (value >> 1) & 3
                if kind == 3:
                    raise bad("invalid zstd block")
                pos += 3 + (1 if kind == 1 else value >> 3)
                if pos > size:
                    raise bad("truncated zstd frame")
                if value & 1:
                    break
            if head[4] & 0x04:  # content checksum
                pos += 4
                if pos > size:
                    raise bad("truncated zstd frame")
            frames += 1
        if not frames:
            raise bad("no zstd frame (empty file)")


class _ZstdModuleReader(io.RawIOBase):
    """Binary stream over zstandard's stream reader: every frame, output bounded by the caller's read size.

    A truncated or empty file is an error (verified structurally at EOF), as with `zstd -d`.
    """

    def __init__(self, zstd, path: Path, source):
        self._zstd, self._path = zstd, path
        self._reader = zstd.ZstdDecompressor().stream_reader(source, read_across_frames=True)

    def readable(self):
        return True

    def readinto(self, buffer):
        try:
            n = self._reader.readinto(buffer)
        except self._zstd.ZstdError as exc:
            raise OSError(f"cannot read compressed rollout {self._path}: {exc}") from exc
        if not n:
            _check_zstd_frames(self._path, self._zstd)
        return n


def resolve_zstd_decoder():
    """The zstd decoder to use for a whole refresh: ('module', zstandard) or ('binary', path); raises ZstdUnavailableError."""
    try:
        import zstandard
        return "module", zstandard
    except ImportError:
        pass
    binary = shutil.which("zstd")
    if binary:
        return "binary", binary
    raise ZstdUnavailableError(f"cannot read compressed Codex rollouts: {ZSTD_INSTALL_HINT}")


@contextlib.contextmanager
def _zstd_text_stream(path: Path, decoder):
    """Decoded text of a .zst file: one TextIOWrapper path for both decoders, so lines are split identically."""
    kind, tool = decoder or resolve_zstd_decoder()
    if kind == "module":
        with path.open("rb") as compressed:
            with io.TextIOWrapper(io.BufferedReader(_ZstdModuleReader(tool, path, compressed)),
                                  encoding="utf-8", errors="replace") as text:
                yield text
        return
    with tempfile.TemporaryFile() as errors:
        proc = subprocess.Popen([tool, "-q", "-d", "-c", "--", str(path)], stdout=subprocess.PIPE, stderr=errors)
        expired = threading.Event()
        def expire():  # the deadline covers consuming stdout too: killing the decoder gives the reader EOF
            expired.set()
            proc.kill()
        timeout = _zstd_timeout(path)
        watchdog = threading.Timer(timeout, expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            try:
                with io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace") as text:
                    yield text
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            returncode = proc.wait()  # still under the watchdog: a decoder that closes stdout and stalls is killed
        finally:
            watchdog.cancel()
        if expired.is_set():
            raise OSError(f"cannot read compressed rollout {path}: zstd did not finish within {timeout:g} s")
        if returncode:
            errors.seek(0)
            detail = errors.read().decode("utf-8", "replace").strip() or "decoder failed"
            raise OSError(f"cannot read compressed rollout {path}: {detail}")


def _zstd_timeout(path: Path) -> float:
    """Total seconds the zstd binary may take for one file: generous, growing with the compressed size."""
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return max(60.0, size / (1 << 20) * 4)


def _read_text_lines(path: Path, *, strict: bool = False, decoder=None) -> Iterable[str]:
    try:
        if not path.name.endswith(".zst"):
            with path.open(errors="replace") as handle:
                yield from handle
            return
        with _zstd_text_stream(path, decoder) as text:
            yield from text
    except OSError:
        if strict:
            raise
        return


def _read_json_lines(path: Path, *, strict: bool = False, decoder=None, diagnostics: dict | None = None) -> Iterable[tuple[int, dict]]:
    """Dict rows with their line numbers. With `diagnostics`, also count malformed, partial and unusable-usage lines."""
    for line_number, raw in enumerate(_read_text_lines(path, strict=strict, decoder=decoder), 1):
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if diagnostics is not None:
                diagnostics["malformed_lines" if raw.endswith(("\n", "\r")) else "partial_lines"] += 1
            continue
        if not isinstance(value, dict):
            if diagnostics is not None:
                diagnostics["malformed_lines"] += 1
            continue
        if diagnostics is not None:
            payload = _mapping(value.get("payload"))
            usage = _mapping(payload.get("info")).get("last_token_usage") if payload.get("type") == "token_count" else None
            if usage is not None and (not isinstance(usage, dict) or parse_iso_timestamp(value.get("timestamp")) is None):
                diagnostics["unparsed_usage_lines"] += 1
        yield line_number, value


def _recent_files(root: Path, pattern: str, start: datetime) -> list[Path]:
    """Return files that could contain an event at or after start.

    A JSONL append updates mtime, so an older resumed session remains eligible.
    The event timestamp remains authoritative once the file is opened.
    """
    if not root.exists():
        return []
    threshold = start.timestamp()
    files = []
    candidates = root.rglob(pattern)
    if pattern == 'rollout-*.jsonl':
        candidates = (*candidates, *root.rglob('rollout-*.jsonl.zst'))
    for path in candidates:
        try:
            if path.stat().st_mtime >= threshold:
                files.append(path)
        except OSError:
            continue
    return sorted(files)


def _first_text(mapping: dict, *keys: str) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _meta_text(*values: object, default: str | None = None, limit: int = 256) -> str | None:
    """First plain, bounded, printable string; anything else never reaches storage."""
    for value in values:
        if isinstance(value, str) and 0 < len(value) <= limit and value.isprintable():
            return value
    return default


def _claude_tariff(usage: object) -> dict | None:
    """Pricing dimensions Claude reports per request; only bounded printable strings survive."""
    usage = usage if isinstance(usage, dict) else {}
    found = {key: text for key in ("speed", "service_tier", "inference_geo")
             if (text := _meta_text(usage.get(key), limit=64)) is not None}
    return found or None


def _merge_tariff(existing: dict | None, incoming: dict | None, latest: bool) -> dict | None:
    """Per key: the latest valid value wins, a sparse row never erases an earlier key."""
    if not incoming:
        return existing
    return {**(existing or {}), **incoming} if latest else {**incoming, **(existing or {})}


_CODEX_TIERS = {"priority": "fast", "fast": "fast", "flex": "flex", "default": "standard"}


def _codex_tariff(settings: object) -> dict | None:
    """Tariff named by a thread_settings_applied row, a full settings snapshot: Codex's "default" is explicit standard, a missing tier
    is not recorded (None, never the previous tier) and an unknown one is kept as is, so pricing leaves it unpriced instead of guessing."""
    tier = _meta_text(_mapping(settings).get("service_tier"), limit=64)
    if not tier:
        return None
    return {"service_tier": _CODEX_TIERS.get(tier.lower(), tier.lower())}


def _number(value: object) -> float | None:
    """A finite float, or None (bools, non-numbers, NaN, infinity and integers too large for a float are dropped)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


MAX_WINDOW_MINUTES = 527040  # one leap year: a longer quota window is not a real one and would only overflow date arithmetic


def _quota_window(slot: str, value: object) -> dict | None:
    window = _mapping(value)
    used, minutes = _number(window.get("used_percent")), window.get("window_minutes")
    if used is None or used < 0 or isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 < minutes <= MAX_WINDOW_MINUTES:
        return None
    resets, resets_at = _number(window.get("resets_at")), None
    if resets is not None and resets > 0:
        try:
            resets_at = datetime.fromtimestamp(resets, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            resets_at = None
    return {"slot": slot, "minutes": minutes, "used_percent": used, "resets_at": resets_at}


def _note_full(last_full: dict, scope: tuple, quota: dict, timestamp: datetime) -> None:
    """Remember, per full window, the time and the reset of the latest retained full evidence."""
    for w in quota.get("windows") or ():
        if (w.get("used_percent") or 0) >= 100:
            last_full[scope + (w["minutes"],)] = (timestamp, parse_iso_timestamp(w.get("resets_at")))


def _full_evidence_due(last_full: dict, scope: tuple, quota: dict, timestamp: datetime) -> bool:
    """A still-full window needs a retained reading when the last retained full evidence is older than half the window, or when its reset moved on
    by more than half the window past the old reset and the time is past that old reset (a new window instance, which the detector must see)."""
    for w in quota.get("windows") or ():
        if (w.get("used_percent") or 0) < 100:
            continue
        kept = last_full.get(scope + (w["minutes"],))
        if kept is None:
            continue
        half = timedelta(minutes=w["minutes"] / 2)
        reset = parse_iso_timestamp(w.get("resets_at"))
        if timestamp - kept[0] > half or (reset and kept[1] and timestamp >= kept[1] and reset - kept[1] > half):
            return True
    return False


def _quota_state(quota: dict) -> tuple:
    """What a quota-only transition compares: the reached type and which windows (by length) are at 100 % or more. An empty snapshot and a snapshot
    with no full window are the same state; a change in any one window's full flag is a transition."""
    return (quota.get("reached"), frozenset(w.get("minutes") for w in quota.get("windows") or () if (w.get("used_percent") or 0) >= 100))


def _codex_quota(value: object) -> dict | None:
    """Compact quota snapshot from a token_count rate_limits object: limit windows and plan only. The credit balance, limit name
    and other account state are never kept. None when there is neither a valid window, a reached-limit type, a limit id nor a plan."""
    limits = _mapping(value)
    windows = [w for slot in ("primary", "secondary") if (w := _quota_window(slot, limits.get(slot))) is not None]
    reached = _meta_text(limits.get("rate_limit_reached_type"), limit=64)
    limit_id, plan_type = _meta_text(limits.get("limit_id"), limit=64), _meta_text(limits.get("plan_type"), limit=64)
    if not windows and reached is None and limit_id is None and plan_type is None:
        return None
    # A present snapshot with no window and no reached type is kept (empty windows): it is the evidence that a limit has recovered.
    return {"limit_id": limit_id, "plan_type": plan_type, "reached": reached, "windows": windows}


_CLAUDE_LIMIT_MINUTES = {"five_hour": 300, "seven_day": 10080}


def _claude_quota(value: object) -> dict | None:
    """Quota object for a rejected request (quotaLimits.status == "rejected"); None for anything else."""
    limits = _mapping(value)
    if limits.get("status") != "rejected":
        return None
    kind = _meta_text(limits.get("rateLimitType"), limit=64)
    resets = _number(limits.get("resetsAt"))
    resets_at = None
    if resets is not None and resets > 0:
        try:
            resets_at = datetime.fromtimestamp(resets, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            resets_at = None
    windows = []
    if kind in _CLAUDE_LIMIT_MINUTES:
        windows.append({"slot": kind, "minutes": _CLAUDE_LIMIT_MINUTES[kind], "used_percent": 100.0, "resets_at": resets_at})
    return {"limit_id": None, "plan_type": None, "reached": kind, "status": "rejected", "resets_at": resets_at, "windows": windows}


def _explicit_turn_id(row: dict, message: dict) -> str | None:
    return _first_text(
        row,
        "turn_id", "turnId",
    ) or _first_text(message, "turn_id", "turnId")


_SYSTEM_REMINDERS_ONLY = re.compile(r"\s*(?:<system-reminder>.*?</system-reminder>\s*)+", re.S)


def _claude_injected_only(content) -> bool:
    """True when a Claude user row's text is only an interruption marker or system reminders: Claude Code wrote it, the user did not."""
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        if any(isinstance(i, dict) and i.get("type") in {"tool_result", "tool_use_result", "image"} for i in content):
            return False
        texts = [i.get("text", "") for i in content if isinstance(i, dict) and i.get("type") == "text"]
        if not texts:
            return False
    else:
        return False
    joined = "\n".join(t for t in texts if isinstance(t, str)).strip()
    return bool(joined) and (joined.startswith("[Request interrupted by user") or bool(_SYSTEM_REMINDERS_ONLY.fullmatch(joined)))


INTERRUPTED = "interrupted"


_CLAUDE_INTERRUPT_MARKERS = frozenset({"[Request interrupted by user]", "[Request interrupted by user for tool use]"})


def _claude_interrupt_marker(row: dict) -> bool:
    """True for the user row Claude Code writes when the user stops a request ("[Request interrupted by user]", or "... for tool use")."""
    if row.get("type") != "user":
        return False
    content = _mapping(row.get("message")).get("content", row.get("content"))
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        if any(not isinstance(i, dict) or i.get("type") != "text" for i in content):
            return False  # an image, tool result or other block next to the text: a real message, not the marker
        texts = [i.get("text", "") for i in content]
    else:
        return False
    found = [t.strip() for t in texts if isinstance(t, str) and t.strip()]
    return bool(found) and all(t in _CLAUDE_INTERRUPT_MARKERS for t in found)  # marker-only: a message quoting it is a real prompt


def _flag_list(keys: set, key) -> list | None:
    return [INTERRUPTED] if key in keys else None


def _is_genuine_user_row(row: dict) -> bool:
    if row.get("type") not in {"user", "user_message"} and _mapping(row.get("message")).get("role") != "user":
        return False
    if row.get("type") == "user" and (row.get("isMeta") is True or row.get("isCompactSummary") is True):
        return False  # Claude Code injected text (skill bodies, local-command caveats, compaction summaries), not typed by the user
    message = _mapping(row.get("message"))
    content = message.get("content", row.get("content"))
    if row.get("type") == "user" and _claude_injected_only(content):
        return False
    if isinstance(content, str):
        return bool(content)
    if not isinstance(content, list):
        return True
    return any(
        not isinstance(item, dict) or item.get("type") not in {"tool_result", "tool_use_result"}
        for item in content
    )


def _claude_cache_write(usage: dict) -> int:
    if counter := usage.get("cache_creation_input_tokens"):
        return _nonnegative_int(counter)
    if usage.get("cache_creation_input_tokens") == 0:
        return 0
    split = _mapping(usage.get("cache_creation"))
    return sum(_nonnegative_int(split.get(key)) for key in _CACHE_CREATION_FIELDS)


def collect_claude(
    root: Path,
    start: datetime,
    end: datetime,
    *,
    paths: list[Path] | None = None,
    strict: bool = False,
) -> list[AttributionRecord]:
    """Collect Claude calls, deduplicating streamed rows by requestId.

    Claude can write several content-block rows for a request.  Early rows may
    contain placeholder output counts, so every token field uses its maximum.
    """
    from tokenatlas import projects as _projects
    calls: dict[str, dict] = {}
    stops: list[list[str]] = []
    multi_repo_cache: dict[str, dict[str, str]] = {}

    def _child_repos(directory: str | None) -> dict[str, str]:
        if not directory:
            return {}
        if directory not in multi_repo_cache:
            multi_repo_cache[directory] = _projects.child_git_repos(directory)
        return multi_repo_cache[directory]

    for path in _paths_for(root, "*.jsonl", start, paths):
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            parts = path.parts
        is_subagent_path = "subagents" in parts
        if is_subagent_path and path.name == "journal.jsonl":
            continue
        subagent_index = parts.index("subagents") if is_subagent_path else 0
        path_session = _meta_text(parts[subagent_index - 1] if subagent_index else None) \
            if is_subagent_path else None
        fallback_session = path_session or _meta_text(path.stem, default="unknown")
        fallback_project = _claude_project_fallback(path, root)
        cowork = path.is_relative_to(COWORK_SESSIONS)
        last_user_turn: str | None = None
        turn_requests: list[str] = []  # request keys of the current turn in this file, in order
        requests_turn: str | None = None  # the explicit turn id those requests carry, if any
        file_cwd: str | None = None
        turn_seq = 0
        turn_repo_refs: dict[int, set[str]] = {}
        session_repo_refs: set[str] = set()
        file_calls: list[tuple[str, int, str | None]] = []
        file_seen_keys: set[str] = set()
        for line_number, row in _read_json_lines(path, strict=strict):
            message = _mapping(row.get("message"))
            usage = message.get("usage")
            timestamp = parse_iso_timestamp(row.get("timestamp"))
            row_uuid = _first_text(row, "uuid", "id")
            row_cwd = _meta_text(row.get("cwd"), limit=4096)
            if row_cwd is not None:
                file_cwd = row_cwd
            # Main-thread transcripts rarely carry the marker; a stopped subagent's file does, and its flag rolls up to the parent turn.
            marker_turn = _meta_text(_explicit_turn_id(row, message))
            if turn_requests and _claude_interrupt_marker(row) and (marker_turn is None or marker_turn == requests_turn):
                stops.append(list(turn_requests))  # resolved after eligibility: the last request kept is the one running
            if _is_genuine_user_row(row):
                turn_seq += 1
                last_user_turn = _meta_text(row_uuid) or _stable_hash({
                    "session": row.get("sessionId"),
                    "timestamp": row.get("timestamp"),
                    "line": line_number,
                })
                # The effective turn of the requests that follow (derived from this row unless they name one), for matching markers.
                turn_requests, requests_turn = [], marker_turn or last_user_turn
            if row.get("type") == "assistant" and isinstance(message.get("content"), list):
                active_cwd = row_cwd or file_cwd
                children = _child_repos(active_cwd)
                if children:
                    for block in message["content"]:
                        if isinstance(block, dict) and block.get("type") == "tool_use":
                            matched = _projects.resolve_child_repo_refs(active_cwd, _mapping(block.get("input")), children)
                            if matched:
                                turn_repo_refs.setdefault(turn_seq, set()).update(matched)
                                session_repo_refs.update(matched)
            quota = _claude_quota(row.get("quotaLimits"))
            if quota is not None and not isinstance(usage, dict):
                usage = {}
            if not isinstance(usage, dict) or timestamp is None:
                continue
            request_id = _first_text(row, "requestId")
            session_id = _meta_text(row.get("sessionId"), default=fallback_session)
            id_synthetic = False
            if not request_id:
                request_id = _first_text(message, "id")
            if not request_id:
                request_id = row_uuid
                id_synthetic = True
            if not request_id:
                request_id = _stable_hash({
                    "session_id": session_id,
                    "timestamp": row.get("timestamp"),
                    "message": {
                        key: message.get(key)
                        for key in ("id", "model", "role")
                        if message.get(key) is not None
                    },
                    "usage": _sanitize_usage(usage),
                })
                id_synthetic = True
            key = str(request_id)
            row_turn = _meta_text(_explicit_turn_id(row, message))
            if row_turn is not None and row_turn != requests_turn:
                turn_requests, requests_turn = [], row_turn  # a new explicit turn: the earlier turn's requests are no candidates
            if not turn_requests or turn_requests[-1] != key:
                turn_requests.append(key)
            values = {
                "fresh_input": _nonnegative_int(usage.get("input_tokens")),
                "cache_read": _nonnegative_int(usage.get("cache_read_input_tokens")),
                "cache_write": _claude_cache_write(usage),
                "output": _nonnegative_int(usage.get("output_tokens")),
                "reasoning": _nonnegative_int(
                    _mapping(usage.get("output_tokens_details")).get("thinking_tokens")
                ),
                "raw_usage": _sanitize_usage(usage) or {},
            }
            parent_session_id = _meta_text(
                row.get("parentSessionId"), row.get("parent_session_id"), path_session)
            stop = message.get("stop_reason")
            has_stop = isinstance(stop, str) and bool(stop)
            existing = calls.get(key)
            if existing is None:
                existing = {**values, "output_final": has_stop, "timestamp": timestamp, "_first": timestamp,
                            "session_id": session_id, "parent_session_id": parent_session_id,
                            "_fallback": (fallback_project, _claude_project_id(path, root)),
                            "_cowork": cowork}
                calls[key] = existing
            else:
                for token_field in ("fresh_input", "cache_read", "cache_write", "output", "reasoning"):
                    existing[token_field] = max(existing[token_field], values[token_field])
                existing["raw_usage"] = _merge_sanitized_usage(
                    existing.get("raw_usage", {}), values["raw_usage"]
                )
                existing["timestamp"] = max(existing["timestamp"], timestamp)
                existing["output_final"] = existing["output_final"] or has_stop
                # A copied request belongs to the session of its earliest row; equal
                # timestamps keep the first one seen, independent of session ids.
                if timestamp < existing["_first"]:
                    existing.update(_first=timestamp, session_id=session_id,
                                    parent_session_id=parent_session_id)

            # Merge dimensions per field: the latest valid value wins, but a sparse
            # streaming row never erases what an earlier row established.
            agent_id = row.get("agentId")
            explicit_turn = _meta_text(_explicit_turn_id(row, message))
            derived_turn = None if is_subagent_path else last_user_turn
            cwd_value = _meta_text(row.get("cwd"), limit=4096)
            turn = explicit_turn or derived_turn
            incoming_ep = _meta_text(row.get("entrypoint"))
            existing_ep = existing.get("entrypoint")
            incoming_is_otel = incoming_ep == "claude-otel"
            existing_is_otel = existing_ep == "claude-otel"
            # Any non-OTEL row (including entrypoint=None) is treated as local and wins cleanly
            # over OTEL-derived rows on requestId merge, regardless of file order or timestamp skew.
            local_wins_over_otel = incoming_is_otel and not existing_is_otel
            otel_replaced_by_local = existing_is_otel and not incoming_is_otel
            latest = (timestamp >= existing["timestamp"] or otel_replaced_by_local) and not local_wins_over_otel
            for name, value in {
                "model": None if quota is not None else _meta_text(message.get("model")),
                "effort": _meta_text(row.get("effort")),
                "quota": quota,
                "project": _project_name(cwd_value) if cwd_value else None,
                "project_id": cwd_value,
                "cwd": cwd_value,
                "turn_id": turn,
                "turn_confidence": None if turn is None else "observed" if explicit_turn else "derived",
                "harness_version": _meta_text(row.get("version"), message.get("version")),
                "entrypoint": incoming_ep,
                "thread_kind": "subagent" if agent_id or is_subagent_path else None,
                "agent": _meta_text(row.get("attributionAgent"), agent_id),
            }.items():
                if name == "entrypoint" and local_wins_over_otel:
                    continue
                if value is not None and (latest or existing.get(name) is None):
                    existing[name] = value
            if (tariff := _claude_tariff(usage)) is not None:
                existing["tariff"] = _merge_tariff(existing.get("tariff"), tariff, latest)
            if latest or "id_synthetic" not in existing:
                existing["id_synthetic"] = id_synthetic
            if key not in file_seen_keys:
                file_seen_keys.add(key)
                file_calls.append((key, turn_seq, row_cwd or file_cwd))

        # Re-attribute calls sitting at a multi-repo parent directory when tool calls unambiguously hit one child git repo.
        for call_key, call_turn_seq, call_cwd in file_calls:
            entry = calls.get(call_key)
            if not entry:
                continue
            parent_cwd = entry.get("cwd") or call_cwd
            children = _child_repos(parent_cwd)
            if not children or entry.get("project_id") != parent_cwd:
                continue
            valid = set(children.values())
            t_refs = turn_repo_refs.get(call_turn_seq, set()) & valid
            s_refs = session_repo_refs & valid
            picked = _projects.pick_child_repo(t_refs, s_refs)
            if picked is not None:
                entry["project_id"] = picked
                entry["project"] = _project_name(picked)

    def eligible(values):
        return not (sum(
            values[field]
            for field in ("fresh_input", "cache_read", "cache_write", "output")
        ) <= 0 and not _raw_usage_requires_record(values.get("raw_usage", {}),
            ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')))
    # The stopped request is chosen among usage-eligible requests before the time window, so the window never changes which one carries the flag.
    usable = {call_id for call_id, values in calls.items() if eligible(values)}
    # A rejected request (quota limit event) has no tokens but is kept; it is never the stopped request.
    retained = {call_id for call_id, values in calls.items() if (call_id in usable or values.get("quota") is not None)
                and start <= values["timestamp"] < end}
    interrupted = {next(k for k in reversed(keys) if k in usable) for keys in stops if any(k in usable for k in keys)}
    records = []
    for call_id, values in calls.items():
        if call_id not in retained:
            continue
        fallback_project, fallback_id = values.pop("_fallback")
        if values.pop("_cowork"):
            values.setdefault("entrypoint", "local-agent")  # Cowork rows often carry no entrypoint
        del values["_first"]
        for name, default in (
            ("model", "unknown"), ("effort", "unknown"), ("entrypoint", "unknown"),
            ("agent", "main"), ("thread_kind", "main"), ("cwd", None), ("turn_id", None),
            ("turn_confidence", "absent"), ("harness_version", None), ("tariff", None), ("quota", None),
            ("project", fallback_project), ("project_id", fallback_id),
        ):
            values.setdefault(name, default)
        values["flags"] = _flag_list(interrupted, call_id)
        records.append(
            AttributionRecord(
                harness="claude", provider="anthropic", call_id=call_id, **values
            )
        )
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))


def _codex_thread(source: object, thread_source: object) -> tuple[str, str, str | None]:
    if isinstance(source, dict) and isinstance(source.get("subagent"), dict):
        subagent = source["subagent"]
        spawn = _mapping(subagent.get("thread_spawn"))
        agent = _meta_text(spawn.get("agent_nickname"), spawn.get("agent_role"),
                           subagent.get("other"), default="subagent")
        return "subagent", agent, _meta_text(spawn.get("parent_thread_id"))
    source_name = _meta_text(thread_source, source, default="main")
    if source_name in {"subagent", "automation"}:
        return source_name, source_name, None
    return "main", "main", None


def _codex_event_turn_id(row: dict, payload: dict) -> str | None:
    for mapping in (payload, row):
        found = _first_text(mapping, "turn_id", "turnId")
        if found:
            return found
    return None


def _codex_user_event_identity(row: dict, payload: dict) -> str | None:
    for mapping in (payload, row):
        found = _first_text(mapping, "event_id", "eventId", "id", "uuid")
        if found:
            return found
    return None


_CODEX_TURN_END = frozenset({"task_complete", "turn_complete", "turn_aborted"})


def collect_codex(
    root: Path,
    start: datetime,
    end: datetime,
    *,
    paths: list[Path] | None = None,
    strict: bool = False,
    decoder=None,
    diagnostics: dict | None = None,
    renames: list | None = None,
    legacy_identity: bool = False,
) -> list[AttributionRecord]:
    """Collect Codex per-turn deltas from rollout JSONL files.

    A forked rollout holds its own session_meta and then a copy of the parent's; only rows with the file's own id (the
    first one) describe it. `legacy_identity` restores the booking from before TOKEN-221 (the last session_meta wins), and
    `renames` receives (legacy_provider, legacy_call_id, provider, call_id, id_synthetic) for each event on which the two
    differ.  Real forks replay no parent token_count rows; a fork format that does is unverified and would count them again.

    A rollout without a usable session ID gets a deterministic synthetic ID
    from its timestamp, source ordinal, and sanitized counters.  Such an
    identity is stable for copied files but remains inherently ambiguous when
    independent sessions emit identical events.
    """
    from tokenatlas import projects as _projects
    calls: dict[tuple[str, str], dict] = {}
    interrupted: set[tuple[str, str]] = set()
    multi_repo_cache: dict[str, dict[str, str]] = {}

    def _child_repos(directory: object) -> dict[str, str]:
        if not isinstance(directory, str) or not directory:
            return {}
        if directory not in multi_repo_cache:
            multi_repo_cache[directory] = _projects.child_git_repos(directory)
        return multi_repo_cache[directory]

    for path in _paths_for(root, "rollout-*.jsonl", start, paths):
        rows = list(_read_json_lines(path, strict=strict, decoder=decoder, diagnostics=diagnostics))
        meta_payload = next(
            (_mapping(row.get("payload")) for _, row in rows if row.get("type") == "session_meta"),
            {},
        )
        session_id_value = _first_text(meta_payload, "id")
        session_id_value = _meta_text(session_id_value)
        session_id = session_id_value or "unknown"
        has_session_meta = session_id_value is not None
        provider = _meta_text(meta_payload.get("model_provider"), default="openai")
        legacy_session_id, legacy_provider = session_id, provider  # what "last session_meta wins" would have used
        originator = "unknown"
        source: object = meta_payload.get("source") or "unknown"
        thread_source: object = meta_payload.get("thread_source")
        cwd: object = _meta_text(meta_payload.get("cwd"), limit=4096)
        model = "unknown"
        effort = "unknown"
        current_turn_id: str | None = None
        turn_confidence = "absent"
        pending_turn_id: str | None = None
        seen_explicit = False  # once a file carries explicit turn ids, derived user events never move the turn
        last_total_signature = None
        counter_segment = 0
        tariff: dict | None = None  # latest thread_settings.service_tier in this file, until it changes
        last_call: tuple[str, str] | None = None  # latest record of the current turn, flagged by a turn_aborted event
        last_quota: dict = {}  # (limit id, plan) -> (reached type, windows at 100 %) of the latest quota seen in this file, for quota-only transitions
        pending_full: dict = {}  # (limit id, plan, window minutes) -> the latest full quota-only reading seen but not retained
        last_full: dict = {}  # (limit id, plan, window minutes) -> (time, reset) of the latest retained full evidence in this file, for checkpoint events
        harness_version = _first_text(meta_payload, "cli_version", "version")
        originator = _meta_text(meta_payload.get("originator"), source, thread_source, default=originator)
        turn_repo_refs: dict[object, set[str]] = {}
        session_repo_refs: set[str] = set()
        file_calls: list[tuple[tuple[str, str], object, object]] = []
        file_seen_keys: set[tuple[str, str]] = set()

        for line_number, row in rows:
            payload = _mapping(row.get("payload"))
            row_type = row.get("type")
            if row_type == "session_meta":
                legacy_session_id = _meta_text(payload.get("id"), default=legacy_session_id)
                legacy_provider = _meta_text(payload.get("model_provider"), default=legacy_provider)
                if not legacy_identity and has_session_meta and _meta_text(payload.get("id"), default=session_id) != session_id:
                    continue  # a fork's copy of its parent's session_meta
                session_id = _meta_text(payload.get("id"), default=session_id)
                provider = _meta_text(payload.get("model_provider"), default=provider)
                source = payload.get("source") or source
                thread_source = payload.get("thread_source") or thread_source
                originator = _meta_text(payload.get("originator"), source, thread_source, default=originator)
                cwd = _meta_text(payload.get("cwd"), default=cwd, limit=4096)
                harness_version = _first_text(payload, "cli_version", "version") or harness_version
                continue
            if row_type == "turn_context":
                model = _meta_text(payload.get("model"), default="unknown")
                effort = _meta_text(payload.get("effort"), payload.get("reasoning_effort"), default="unknown")
                cwd = _meta_text(payload.get("cwd"), default=cwd, limit=4096)
                explicit_turn = _meta_text(_codex_event_turn_id(row, payload))
                if explicit_turn:
                    current_turn_id, turn_confidence, seen_explicit = explicit_turn, "observed", True
                elif not seen_explicit:
                    current_turn_id = pending_turn_id
                    turn_confidence = "derived" if pending_turn_id else "absent"
                pending_turn_id = None
                continue
            if row_type == "event_msg" and payload.get("type") == "thread_settings_applied":
                tariff = _codex_tariff(payload.get("thread_settings"))
                continue
            explicit_turn = _meta_text(_codex_event_turn_id(row, payload))
            if explicit_turn:  # task_started, item_completed, token_usage_record, ... name their turn
                current_turn_id, turn_confidence, seen_explicit = explicit_turn, "observed", True
                pending_turn_id = explicit_turn
            if row_type != "event_msg" or payload.get("type") != "token_count":
                event_type = payload.get("type")
                if row_type == "response_item" and event_type in {"function_call", "custom_tool_call", "local_shell_call"}:
                    children = _child_repos(cwd)
                    if children:
                        raw_args = payload.get("arguments") or payload.get("input") or payload.get("action")
                        parsed_args = raw_args
                        if isinstance(raw_args, str):
                            try:
                                parsed_args = json.loads(raw_args)
                            except ValueError:
                                parsed_args = {"command": raw_args}
                        matched = _projects.resolve_child_repo_refs(cwd, parsed_args, children)
                        if matched:
                            tkey = current_turn_id if current_turn_id is not None else "__init__"
                            turn_repo_refs.setdefault(tkey, set()).update(matched)
                            session_repo_refs.update(matched)
                if row_type == "event_msg" and event_type in _CODEX_TURN_END:
                    if event_type == "turn_aborted" and last_call is not None \
                            and calls[last_call]["turn_id"] == current_turn_id:
                        interrupted.add(last_call)
                    last_call = None
                    seen_explicit = False  # explicitness is per turn: a legacy-style turn may follow in the same file
                    continue
                if explicit_turn or seen_explicit:
                    continue
                if event_type == "task_started":
                    last_call = None
                    current_turn_id = pending_turn_id = None
                    turn_confidence = "absent"
                elif (row_type == "event_msg" and event_type in {"user_message", "user_input"}) or (
                        row_type == "response_item" and event_type == "message" and payload.get("role") == "user"):
                    last_call = None
                    current_turn_id = pending_turn_id = _meta_text(_codex_user_event_identity(row, payload))
                    turn_confidence = "derived" if current_turn_id else "absent"
                continue
            info = _mapping(payload.get("info"))
            usage = info.get("last_token_usage")
            timestamp = parse_iso_timestamp(row.get("timestamp"))

            def note_rename(call_id: str, suffix: str, synthetic: bool) -> None:
                if renames is None:
                    return
                legacy_call_id = f"{legacy_session_id}:{suffix}"
                if (legacy_provider, legacy_call_id) != (provider, call_id):
                    renames.append((legacy_provider, legacy_call_id, provider, call_id, synthetic))

            def quota_event() -> None:
                """A token_count that produces no usage record (quota-only, repeated counters, zero tokens) still reports the account's limits: keep a
                zero-token quota event when they changed since the last quota in this file (reached type, or a window crossing 100 %), so the moment a
                limit is reached (the requests then fail and carry no usage) and its recovery are not lost.

                A still-full window also needs retained evidence at least every window length while readings continue, so the detector sees an
                expiry only across a real gap. The last full reading seen but not retained is remembered; when a new full reading arrives more than
                half a window after the last retained evidence, the remembered one (the reading just before the gap) is retained first."""
                quota = _codex_quota(payload.get("rate_limits"))
                if quota is None or timestamp is None:
                    return
                scope = (quota.get("limit_id"), quota.get("plan_type"))
                state = _quota_state(quota)
                thread_kind, agent, parent_session_id = _codex_thread(source, thread_source)
                ordinal = row.get("ordinal")
                identity = ordinal if ordinal is not None else _stable_hash({"timestamp": row.get("timestamp"), "quota": quota})
                if has_session_meta:
                    call_id, synthetic = f"{session_id}:{identity}:quota", ordinal is None
                    note_rename(call_id, f"{identity}:quota", synthetic)
                else:
                    call_id, synthetic = "synthetic:" + _stable_hash({"timestamp": row.get("timestamp"), "ordinal": ordinal, "quota": quota}), True
                this = ((provider, call_id), {
                    "timestamp": timestamp, "session_id": session_id, "call_id": call_id, "model": "unknown", "effort": "unknown",
                    "project": _project_name(cwd), "project_id": str(cwd) if isinstance(cwd, str) and cwd else "unknown",
                    "cwd": cwd if isinstance(cwd, str) else None, "turn_id": current_turn_id, "turn_confidence": turn_confidence,
                    "parent_session_id": parent_session_id, "harness_version": harness_version, "entrypoint": originator,
                    "thread_kind": thread_kind, "agent": agent, "fresh_input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "reasoning": 0,
                    "raw_usage": {"input_tokens": 0, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 0,
                                  "reasoning_output_tokens": 0},
                    "id_synthetic": synthetic, "tariff": None, "quota": {**quota, "status": "event"}}, quota)
                fulls = [scope + (w["minutes"],) for w in quota.get("windows") or () if (w.get("used_percent") or 0) >= 100]

                def retain(item) -> None:
                    calls.setdefault(item[0], item[1])
                    _note_full(last_full, scope, item[2], item[1]["timestamp"])
                    for k in fulls:
                        pending_full.pop(k, None)

                for k in fulls:  # the reading just before a gap is retained before the new one is judged
                    kept, seen = last_full.get(k), pending_full.get(k)
                    if kept and seen and timestamp - kept[0] > timedelta(minutes=k[2] / 2) and seen[1]["timestamp"] > kept[0]:
                        calls.setdefault(seen[0], seen[1])
                        _note_full(last_full, scope, seen[2], seen[1]["timestamp"])
                if state != last_quota.get(scope, (None, frozenset())) or _full_evidence_due(last_full, scope, quota, timestamp):
                    last_quota[scope] = state
                    retain(this)
                else:
                    for k in fulls:
                        pending_full[k] = this

            if not isinstance(usage, dict) or timestamp is None:
                quota_event()
                continue
            cumulative = _mapping(info.get("total_token_usage"))
            if cumulative:
                signature = tuple(
                    _nonnegative_int(cumulative.get(field)) for field in (
                        "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                        "output_tokens", "reasoning_output_tokens", "total_tokens",
                    )
                )
                if signature == last_total_signature:
                    quota_event()
                    continue
                if last_total_signature is not None and any(
                    new < old for new, old in zip(signature, last_total_signature)
                ):
                    counter_segment += 1
                last_total_signature = signature
            total_input = _nonnegative_int(usage.get("input_tokens"))
            cache_read = _nonnegative_int(usage.get("cached_input_tokens"))
            cache_write = _nonnegative_int(usage.get("cache_write_input_tokens"))
            output = _nonnegative_int(usage.get("output_tokens"))
            reasoning = _nonnegative_int(usage.get("reasoning_output_tokens"))
            raw_usage = _sanitize_usage(usage) or {}
            if (
                total_input + cache_read + cache_write + output + reasoning <= 0
                and not _raw_usage_requires_record(raw_usage,
                    ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens'))
            ):
                quota_event()
                continue
            thread_kind, agent, parent_session_id = _codex_thread(source, thread_source)
            ordinal = row.get("ordinal")
            if has_session_meta:
                event_identity = ordinal if ordinal is not None else _stable_hash({
                    "timestamp": row.get("timestamp"),
                    "total": _sanitize_usage(cumulative) if cumulative else raw_usage,
                    "segment": counter_segment,
                })
                call_id = f"{session_id}:{event_identity}:token_count"
                id_synthetic = ordinal is None and not cumulative
                note_rename(call_id, f"{event_identity}:token_count", id_synthetic)
            else:
                call_id = "synthetic:" + _stable_hash({
                    "timestamp": row.get("timestamp"),
                    "ordinal": ordinal,
                    "segment": counter_segment,
                    "usage": _sanitize_usage(usage),
                    "total": _sanitize_usage(info.get("total_token_usage")),
                })
                id_synthetic = True
            key = (provider, call_id)
            candidate = {
                "timestamp": timestamp,
                "session_id": session_id,
                "call_id": call_id,
                "model": model,
                "effort": effort,
                "project": _project_name(cwd),
                "project_id": str(cwd) if isinstance(cwd, str) and cwd else "unknown",
                "cwd": cwd if isinstance(cwd, str) else None,
                "turn_id": current_turn_id,
                "turn_confidence": turn_confidence,
                "parent_session_id": parent_session_id,
                "harness_version": harness_version,
                "entrypoint": originator,
                "thread_kind": thread_kind,
                "agent": agent,
                "fresh_input": max(0, total_input - cache_read - cache_write),
                "cache_read": cache_read,
                "cache_write": cache_write,
                "output": output,
                "reasoning": reasoning,
                "raw_usage": raw_usage,
                "id_synthetic": id_synthetic,
                "tariff": tariff,
                "quota": _codex_quota(payload.get("rate_limits")),
            }
            if candidate["quota"] is not None:
                scope = (candidate["quota"].get("limit_id"), candidate["quota"].get("plan_type"))
                last_quota[scope] = _quota_state(candidate["quota"])
                _note_full(last_full, scope, candidate["quota"], timestamp)
                for w in candidate["quota"].get("windows") or ():
                    pending_full.pop(scope + (w["minutes"],), None)
            existing = calls.get(key)
            if existing is None:
                calls[key] = candidate
            else:
                for token_field in ("fresh_input", "cache_read", "cache_write", "output", "reasoning"):
                    existing[token_field] = max(existing[token_field], candidate[token_field])
                existing["raw_usage"] = _merge_sanitized_usage(
                    existing.get("raw_usage", {}), raw_usage
                )
                existing["tariff"] = _merge_tariff(existing.get("tariff"), tariff, timestamp >= existing["timestamp"])
                existing["quota"] = candidate["quota"] or existing.get("quota") if timestamp >= existing["timestamp"] \
                    else existing.get("quota") or candidate["quota"]
                if timestamp >= existing["timestamp"]:
                    existing.update({
                        field: candidate[field]
                        for field in (
                            "timestamp", "model", "effort", "project", "project_id", "cwd",
                            "turn_id", "turn_confidence", "parent_session_id", "harness_version",
                            "entrypoint", "thread_kind", "agent",
                        )
                    })
            last_call = key
            if key not in file_seen_keys:
                file_seen_keys.add(key)
                file_calls.append((key, current_turn_id if current_turn_id is not None else "__init__", cwd))

        # Re-attribute calls sitting at a multi-repo parent directory when tool calls unambiguously hit one child git repo.
        for call_key, call_turn_key, call_cwd in file_calls:
            entry = calls.get(call_key)
            if not entry:
                continue
            parent_cwd = entry.get("cwd") or call_cwd
            children = _child_repos(parent_cwd)
            if not children or entry.get("project_id") != parent_cwd:
                continue
            valid = set(children.values())
            t_refs = turn_repo_refs.get(call_turn_key, set()) & valid
            s_refs = session_repo_refs & valid
            picked = _projects.pick_child_repo(t_refs, s_refs)
            if picked is not None:
                entry["project_id"] = picked
                entry["project"] = _project_name(picked)
    records = [
        AttributionRecord(harness="codex", provider=provider, **values, flags=_flag_list(interrupted, (provider, values["call_id"])))
        for (provider, _), values in calls.items()
        if start <= values["timestamp"] < end
    ]
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))


def collect_pi(
    root: Path,
    start: datetime,
    end: datetime,
    *,
    paths: list[Path] | None = None,
    strict: bool = False,
) -> list[AttributionRecord]:
    """Collect Pi response usage and deduplicate copied fork history."""
    calls: dict[tuple[str, str], dict] = {}
    environment_times: dict[tuple[str, str], tuple[datetime, str]] = {}
    interrupted: set[tuple[str, str]] = set()
    for path in _paths_for(root, "*.jsonl", start, paths):
        rows = list(_read_json_lines(path, strict=strict))
        session = next((row for _, row in rows if row.get("type") == "session"), {})
        session_id = _meta_text(session.get("id"), path.stem, default="unknown")
        session_started = parse_iso_timestamp(session.get("timestamp"))
        cwd = _meta_text(session.get("cwd"), limit=4096)
        version = session.get("version")
        harness_version = str(version) if isinstance(version, int) and not isinstance(version, bool) \
            else _meta_text(version, limit=64)
        last_user_turn: str | None = None
        last_call: tuple[str, str] | None = None  # latest record of the current turn
        for _, row in rows:
            message = _mapping(row.get("message"))
            usage = message.get("usage")
            if row.get("type") == "message" and _is_genuine_user_row(row):
                last_user_turn = _meta_text(row.get("id"))
                last_call = None
            is_assistant = row.get("type") == "message" and message.get("role") == "assistant"
            aborted = is_assistant and message.get("stopReason") == "aborted"
            if not is_assistant or not isinstance(usage, dict):
                if aborted and last_call is not None:  # stopped before any usage was written: the turn's last request was running
                    interrupted.add(last_call)
                continue
            timestamp = parse_iso_timestamp(row.get("timestamp") or message.get("timestamp"))
            if timestamp is None:
                continue
            raw_usage = _sanitize_usage(usage) or {}
            provider = _meta_text(message.get("provider"), default="unknown")
            environment = clean_environment(usage.get("emissions"), provider)
            response_id = _first_text(message, "responseId", "response_id")
            id_synthetic = response_id is None
            call_id = response_id or "synthetic:" + _stable_hash({
                "entry_id": row.get("id"), "timestamp": timestamp.isoformat(),
                "provider": provider, "model": message.get("model"), "usage": raw_usage,
            })
            values = {
                "fresh_input": _nonnegative_int(usage.get("input")),
                "cache_read": _nonnegative_int(usage.get("cacheRead")),
                "cache_write": _nonnegative_int(usage.get("cacheWrite")),
                "output": _nonnegative_int(usage.get("output")),
                "reasoning": _nonnegative_int(usage.get("reasoning")),
            }
            if sum(values[field] for field in ("fresh_input", "cache_read", "cache_write", "output")) <= 0 \
                    and not _raw_usage_requires_record(raw_usage, ("input", "cacheRead", "cacheWrite", "output")):
                if aborted and last_call is not None:
                    interrupted.add(last_call)
                continue
            candidate = {
                "timestamp": timestamp, "session_id": session_id, "call_id": call_id,
                "model": _meta_text(message.get("model"), default="unknown"), "effort": "unknown",
                "project": _project_name(cwd), "project_id": cwd or "unknown", "cwd": cwd,
                "turn_id": last_user_turn, "turn_confidence": "derived" if last_user_turn else "absent",
                "parent_session_id": None, "harness_version": harness_version, "entrypoint": "unknown",
                "thread_kind": "main", "agent": "main", "raw_usage": raw_usage,
                "id_synthetic": id_synthetic,
                "environment": environment,
                "session_started": session_started or timestamp,
                **values,
            }
            key = (provider, call_id)
            last_call = key
            if aborted:
                interrupted.add(key)
            existing = calls.get(key)
            if existing is None:
                calls[key] = candidate
                if environment is not None:
                    environment_times[key] = (timestamp, json.dumps(environment, sort_keys=True))
                continue
            for token_field in ("fresh_input", "cache_read", "cache_write", "output", "reasoning"):
                existing[token_field] = max(existing[token_field], candidate[token_field])
            existing["raw_usage"] = _merge_sanitized_usage(existing["raw_usage"], raw_usage)
            if environment is not None:
                environment_order = (timestamp, json.dumps(environment, sort_keys=True))
                if key not in environment_times or environment_order > environment_times[key]:
                    existing["environment"] = environment
                    environment_times[key] = environment_order
            existing["timestamp"] = max(existing["timestamp"], timestamp)
            if candidate["session_started"] < existing["session_started"]:
                for field in ("session_id", "project", "project_id", "cwd", "harness_version", "session_started"):
                    existing[field] = candidate[field]
    records = []
    for (provider, _), values in calls.items():
        values["session_started_at"] = values.pop("session_started")
        selected = environment_times.get((provider, values["call_id"]))
        values["environment_observed_at"] = selected[0] if selected else None
        if start <= values["timestamp"] < end:
            records.append(AttributionRecord(harness="pi", provider=provider, flags=_flag_list(interrupted, (provider, values["call_id"])), **values))
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))


def _millisecond_timestamp(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


_OPENCODE_GENERATIONS = (("message", "session"), ("session_message", "session_v2"))  # legacy first: it wins for ids present in both
_OPENCODE_MESSAGE_LIKE = re.compile(r"(?:^|_)(?:messages?|parts?)(?:_|$)")  # tables whose newest usage row the stale check compares
_OPENCODE_TOKEN_SUM = (
    "COALESCE(CAST(json_extract(data,'$.tokens.input') AS REAL),0)+COALESCE(CAST(json_extract(data,'$.tokens.output') AS REAL),0)"
    "+COALESCE(CAST(json_extract(data,'$.tokens.reasoning') AS REAL),0)+COALESCE(CAST(json_extract(data,'$.tokens.cache.read') AS REAL),0)"
    "+COALESCE(CAST(json_extract(data,'$.tokens.cache.write') AS REAL),0)"
)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _opencode_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in connection.execute(f"PRAGMA table_info({_quote(table)})")}


def _opencode_rows(
    connection: sqlite3.Connection,
    table: str,
    session_table: str,
    tables: set[str],
    diagnostics: dict,
    problems: list[str],
) -> list[sqlite3.Row] | None:
    """Read one OpenCode message generation. Only id, session_id and data (plus type for session_message) are required;
    other columns read as NULL when absent, and so is the whole session side when its table is missing. Returns None when the
    generation is unreadable (reason appended to problems)."""
    if table not in tables:
        return []  # nothing to read: at most the session table of this generation exists (metadata without messages)
    message_columns = _opencode_columns(connection, table)
    # The session table can be missing (a partial migration, or a layout whose session metadata lives elsewhere): the messages are
    # still read, with parent, directory and version unknown, and each such row is counted in orphan_rows (TOKEN-205).
    if session_table not in tables:  # the other generation's session table still holds the parent, directory and version
        session_table = next((t for _, t in _OPENCODE_GENERATIONS if t in tables), session_table)
    has_session = session_table in tables
    session_columns = _opencode_columns(connection, session_table) if has_session else set()
    required = {"id", "session_id", "data"} | ({"type"} if table == "session_message" else set())  # V2 rows carry no role; type says assistant
    if not required <= message_columns or (has_session and "id" not in session_columns):
        diagnostics["schema_errors"] += 1
        problems.append(f"{table}/{session_table} lack required columns ({', '.join(sorted(required))}{' / id' if has_session else ''})")
        return None
    pick = lambda alias, columns, column: f'{alias}."{column}"' if column in columns else "NULL"
    return connection.execute(f'''
        SELECT m.id, m.session_id, {pick("m", message_columns, "time_created")} AS time_created,
               {pick("m", message_columns, "time_updated")} AS time_updated, m.data,
               {pick("m", message_columns, "type")} AS message_type, {pick("s", session_columns, "parent_id")} AS parent_id,
               {pick("s", session_columns, "directory")} AS directory, {pick("s", session_columns, "version")} AS version,
               {pick("m", message_columns, "seq")} AS seq, {pick("s", session_columns, "id")} AS session_row
        FROM {_quote(table)} AS m {f'LEFT JOIN {_quote(session_table)} AS s ON s.id = m.session_id' if has_session else ''}
    ''').fetchall()


def _opencode_newest_usage_ms(connection: sqlite3.Connection, tables: set[str], diagnostics: dict, problems: list[str]) -> int | None:
    """Newest time_created among message-like rows that carry non-zero token counts, computed without the parser (no join, no role/type test).

    A table the check cannot read (no time_created/data, or no JSON support) is counted in checks_skipped with a note, not skipped silently."""
    newest = None
    for table in sorted(tables):
        if not _OPENCODE_MESSAGE_LIKE.search(table):
            continue
        columns = _opencode_columns(connection, table)
        if not {"time_created", "data"} <= columns:
            diagnostics["checks_skipped"] += 1
            problems.append(f"stale-parser check skipped for {table}: no time_created/data column")
            continue
        try:
            # instr() discards rows without a tokens object before any JSON parsing (the legacy part table is the bulk of the file).
            value = connection.execute(
                f"SELECT MAX(time_created) FROM {_quote(table)} WHERE instr(data,'\"tokens\"')>0 AND "
                f"CASE WHEN json_valid(data) THEN {_OPENCODE_TOKEN_SUM} ELSE 0 END > 0"
            ).fetchone()[0]
        except sqlite3.OperationalError as exc:
            diagnostics["checks_skipped"] += 1
            problems.append(f"stale-parser check skipped for {table}: {exc}")
            continue
        if isinstance(value, (int, float)) and (newest is None or value > newest):
            newest = int(value)
    return newest


def collect_opencode(
    db_path: Path,
    start: datetime,
    end: datetime,
    diagnostics: dict | None = None,
) -> list[AttributionRecord]:
    """Collect per-assistant-call usage from OpenCode's local SQLite store.

    OpenCode keeps two generations of the message log in one database: the legacy message/session
    tables and (since the V2 migration) session_message/session_v2. Both are read in one read
    transaction. Message ids survive the migration, and the legacy row is the frozen original, so it wins
    for an id present in both; session_message only adds ids the legacy tables never had. Usage lives in
    each message's data.tokens. session_part is not read: it carries no token counters (the legacy part
    table's step-finish tokens only repeat the message-level counters).
    A V2 row has no parentID: its turn is the nearest preceding user/synthetic row of the session by seq (on the
    real database this equals the legacy parentID for 12,563 of 12,566 shared ids).
    `diagnostics["source_newest_ms"]` (int or None) receives the newest token-bearing source row for the stale-parser
    check; `diagnostics["notes"]` receives the human-readable reasons behind schema errors.
    """
    reported = diagnostics
    diagnostics = {} if diagnostics is None else diagnostics
    for key in ("malformed_lines", "unparsed_usage_lines", "schema_errors", "stale_parser", "orphan_rows", "checks_skipped"):
        diagnostics.setdefault(key, 0)
    problems: list[str] = []
    path = Path(db_path).expanduser().resolve()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")  # one snapshot for the catalog and every SELECT below
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not any(t in tables for pair in _OPENCODE_GENERATIONS for t in pair):
            raise sqlite3.OperationalError("no such table: message/session or session_message/session_v2")
        rows, readable = [], 0
        for table, session_table in _OPENCODE_GENERATIONS:
            generation = _opencode_rows(connection, table, session_table, tables, diagnostics, problems)
            if generation is not None:
                readable += bool(table in tables)
                rows += generation
        diagnostics["source_newest_ms"] = _opencode_newest_usage_ms(connection, tables, diagnostics, problems)
        connection.execute("COMMIT")
    finally:
        connection.close()
    if problems:
        diagnostics["notes"] = problems
    if reported is None and problems and not readable:
        raise sqlite3.OperationalError("unsupported OpenCode schema: " + "; ".join(problems))
    # V2 rows have no parentID; the turn is the nearest preceding user/synthetic message of the session (validated against legacy parentID).
    v2_turn: dict[str, str] = {}
    last_prompt: dict[str, str] = {}
    for row in sorted((r for r in rows if r["seq"] is not None), key=lambda r: (str(r["session_id"]), r["seq"])):
        if row["message_type"] in ("user", "synthetic"):
            last_prompt[row["session_id"]] = row["id"]
        elif row["session_id"] in last_prompt:
            v2_turn[row["id"]] = last_prompt[row["session_id"]]
    records = []
    anchors: list[tuple[str, str | None, datetime, str]] = []  # every request with usage, in or out of the window
    aborts: list[tuple[str, str | None, str | None, datetime | None]] = []  # (session, turn, own call id): an abort usually carries no tokens, so it is read before the token guards
    seen_ids: set[str] = set()
    abort_ids: set[str | None] = set()
    for row in rows:
        row_id = _meta_text(row["id"])
        if row["session_row"] is None:
            diagnostics["orphan_rows"] += 1  # message without a session row: still read, with no parent/directory/version
        try:
            data = json.loads(row["data"])
        except (TypeError, ValueError):
            diagnostics["malformed_lines"] += 1
            continue
        if not isinstance(data, dict):
            diagnostics["malformed_lines"] += 1
            continue
        role = data.get("role") or row["message_type"]
        if role != "assistant":
            continue
        time_data = _mapping(data.get("time"))
        error = _mapping(data.get("error"))
        aborted = error.get("name") == "MessageAbortedError" or error.get("type") == "aborted"  # legacy name / V2 type
        if aborted and not (row_id and row_id in abort_ids):  # one abort per message id: the legacy copy is read first and wins when usable
            abort_at = _millisecond_timestamp(
                time_data.get("completed") or time_data.get("created") or row["time_updated"] or row["time_created"])
            if abort_at is not None and row_id:
                abort_ids.add(row_id)  # claimed only once the event is usable, so a valid V2 copy can replace an unusable legacy one
            aborts.append((_meta_text(row["session_id"], default="unknown"), _meta_text(_first_text(data, "parentID", "parentId"), v2_turn.get(row["id"])),
                           str(row["id"]) if row["id"] else None, abort_at))
        usage = data.get("tokens")
        if not isinstance(usage, dict):
            # A request still in flight, or one that failed (provider.auth, aborted) without usage, has nothing to count.
            if "error" not in data and ("finish" in data or time_data.get("completed")):
                diagnostics["unparsed_usage_lines"] += 1
            continue
        timestamp = _millisecond_timestamp(
            time_data.get("completed") or time_data.get("created") or row["time_updated"] or row["time_created"]
        )
        if timestamp is None:
            diagnostics["unparsed_usage_lines"] += 1
            continue
        in_window = start <= timestamp < end  # requests outside the window still anchor an abort, so fresh and incremental reads agree
        raw_usage = _sanitize_usage(usage) or {}
        cache = _mapping(usage.get("cache"))
        values = {
            "fresh_input": _nonnegative_int(usage.get("input")),
            "cache_read": _nonnegative_int(cache.get("read")),
            "cache_write": _nonnegative_int(cache.get("write")),
            # OpenCode's own stats add reasoning to output; normalize to the
            # repository convention where reasoning is a subset of output.
            "output": _nonnegative_int(usage.get("output")) + _nonnegative_int(usage.get("reasoning")),
            "reasoning": _nonnegative_int(usage.get("reasoning")),
        }
        if sum(values[field] for field in ("fresh_input", "cache_read", "cache_write", "output")) <= 0 \
                and not _raw_usage_requires_record(raw_usage, ("input", "output", "reasoning", "cache")):
            continue
        # Legacy rows are read first. Only claim an id after the row is a usable
        # observation, so an unusable legacy row can fall back to its V2 copy.
        if row_id:
            if row_id in seen_ids:
                continue
            seen_ids.add(row_id)
        call_id = str(row["id"] or "synthetic:" + _stable_hash({
            "session": row["session_id"], "timestamp": timestamp.isoformat(), "usage": raw_usage,
        }))
        cwd = _meta_text(_mapping(data.get("path")).get("cwd"), row["directory"], limit=4096)
        parent = _meta_text(row["parent_id"])
        turn_id = _meta_text(_first_text(data, "parentID", "parentId"), v2_turn.get(row["id"]))
        model_data = _mapping(data.get("model"))
        anchors.append((_meta_text(row["session_id"], default="unknown"), turn_id, timestamp, call_id))
        if not in_window:
            continue
        records.append(AttributionRecord(
            harness="opencode", provider=_meta_text(data.get("providerID"), model_data.get("providerID"), default="unknown"),
            timestamp=timestamp, session_id=_meta_text(row["session_id"], default="unknown"), call_id=call_id,
            model=_meta_text(data.get("modelID"), model_data.get("modelID"), model_data.get("id"), default="unknown"),
            effort=_meta_text(data.get("variant"), model_data.get("variant"), default="unknown"),
            project=_project_name(cwd), project_id=cwd or "unknown", cwd=cwd,
            entrypoint="unknown", thread_kind="subagent" if parent else "main",
            agent=_meta_text(data.get("agent"), default="unknown"), turn_id=turn_id,
            turn_confidence="observed" if turn_id else "absent", parent_session_id=parent,
            harness_version=str(row["version"]) if row["version"] is not None else None,
            raw_usage=raw_usage, id_synthetic=not bool(row["id"]),
            **values,
        ))
    if aborts:
        by_id = {r.call_id: i for i, r in enumerate(records)}
        flagged: set[int] = set()
        for session, turn, own, at in aborts:
            if own in by_id:  # the aborted message itself carries usage
                flagged.add(by_id[own])
                continue
            same = [a for a in anchors if turn and at and a[0] == session and a[1] == turn and a[2] <= at]
            if same:  # the latest request of the turn up to the abort was the one running; it counts only if this read retains it
                target = max(same, key=lambda a: (a[2], a[3]))[3]
                if target in by_id:
                    flagged.add(by_id[target])
        records = [replace(r, flags=[INTERRUPTED]) if i in flagged else r for i, r in enumerate(records)]
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))


def reconcile_codex_rollout(path: Path) -> dict:
    """Compare deltas with cumulative totals, accounting for counter resets."""
    fields = (
        "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
        "output_tokens", "reasoning_output_tokens",
    )
    summed = {field: 0 for field in fields}
    final_snapshot = None
    completed_segments = {field: 0 for field in fields}
    segments = 0
    calls = 0
    last_total_signature = None
    for _, row in _read_json_lines(path):
        payload = _mapping(row.get("payload"))
        if row.get("type") != "event_msg" or payload.get("type") != "token_count":
            continue
        info = _mapping(payload.get("info"))
        last = info.get("last_token_usage")
        total = _mapping(info.get("total_token_usage"))
        if total:
            normalized_total = {
                field: _nonnegative_int(total.get(field)) for field in fields
            }
            signature = tuple(
                _nonnegative_int(total.get(field))
                for field in (*fields, "total_tokens")
            )
            if signature == last_total_signature:
                continue
            if final_snapshot is not None and any(
                normalized_total[field] < final_snapshot[field] for field in fields
            ):
                for field in fields:
                    completed_segments[field] += final_snapshot[field]
                segments += 1
            last_total_signature = signature
        if isinstance(last, dict):
            calls += 1
            for field in fields:
                summed[field] += _nonnegative_int(last.get(field))
        if total:
            final_snapshot = normalized_total
    cumulative = None
    if final_snapshot is not None:
        cumulative = {
            field: completed_segments[field] + final_snapshot[field] for field in fields
        }
        segments += 1
    differences = {
        field: summed[field] - cumulative[field] for field in fields
    } if cumulative is not None else None
    return {
        "calls": calls,
        "summed": summed,
        "final": cumulative,
        "final_snapshot": final_snapshot,
        "segments": segments,
        "differences": differences,
        "matches": differences is not None and all(value == 0 for value in differences.values()),
    }


# ---------------------------------------------------------------------------
# Antigravity collector (App, CLI, IDE, Web, SDK)
# ---------------------------------------------------------------------------

_AG_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_AG_DISPLAY_EFFORT_RE = re.compile(r"^(?P<name>.+?)\s*\((?P<effort>none|minimal|low|medium|high|xhigh|max|ultra|auto)\)\s*$", re.I)
_AG_SUFFIX_EFFORT_RE = re.compile(r"^(?P<name>.+?)(?:-tiered)?-(?P<effort>minimal|low|medium|high|xhigh|max|ultra)$", re.I)
_AG_RESET_ISO_RE = re.compile(r"\b(20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d))\b")
_AG_RESET_REL_RE = re.compile(
    r"\bresets?\s+in\s+(?:(?P<d>\d+)\s*d(?:ays?)?\s*)?(?:(?P<h>\d+)\s*h(?:ours?)?\s*)?(?:(?P<m>\d+)\s*m(?:in(?:utes?)?)?(?!o)\s*)?(?:(?P<s>\d+)\s*s(?:ec(?:onds?)?)?)?",
    re.I,
)
_AG_FIVE_HOUR_RE = re.compile(r"\b(?:5|five)[- ]hour\b", re.I)
_AG_WEEKLY_RE = re.compile(r"\b(?:weekly|7[- ]day)\b", re.I)
_AG_GEMINI_LIMIT_RE = re.compile(
    r"\bgemini(?:[\s\-]+(?:\d+(?:\.\d+)*|[a-z0-9_]+)){0,3}\s+(?:quota|usage|limit)\b"
    r"|\b(?:quota|usage|limit)\b(?:\s+(?:exceeded|reached|exhausted|for|on|of|in|by|the|your|our|all|models?))+\s+gemini\b",
    re.I,
)
_AG_TRAJ_SOURCE_INT = {
    1: "antigravity-app",   # CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT
    17: "antigravity-cli",  # CORTEX_TRAJECTORY_SOURCE_CLI
}
_AG_GENERIC_MODELS = frozenset({"", "unknown", "gemini-default", "gemini-3-flash-a"})
_AG_GENERIC_AGENTS = frozenset({"", "worker", "subagent", "agent", "default", "unknown"})
_AG_ROLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_AG_ROLE_STOPWORDS = frozenset({
    "a", "an", "the", "this", "that", "one", "my", "our", "your", "all", "here", "everyone",
    "working", "helping", "acting", "running", "using", "now", "in", "on", "to", "for", "with",
    "not", "no", "yes", "just", "also", "still", "already", "being", "asked", "given", "told",
    "assigned", "responsible", "expected", "required", "supposed", "about", "going", "ready",
    "free", "able", "part", "member", "agent", "worker", "subagent", "assistant", "ai", "model",
    "antigravity", "claude", "codex", "gemini", "coordinator",
})
_AG_ROLE_PATTERNS = (
    re.compile(r"recorded on the board as #\d+ for @([A-Za-z0-9][A-Za-z0-9_-]{0,31})(?=[\s:,)\].]|$)"),
    re.compile(r"\bYou are ([A-Za-z0-9][A-Za-z0-9_-]{0,31}),\s+one agent in a swarm\b"),
)
_AG_LEADING_MENTION_RE = re.compile(
    r"^(?:\[Message\][^\n]*?content=\s*|<USER_REQUEST>\s*)*@([A-Za-z0-9][A-Za-z0-9_-]{0,31})(?=[\s:,)\]]|$)"
)
_AG_SECONDARY_ROLE_PATTERNS = (
    re.compile(r'\bname\s*=\s*["\']([A-Za-z0-9][A-Za-z0-9_-]{0,31})["\']'),
    re.compile(r"\bYou are this swarm's (?:stall\s+)?([A-Za-z0-9][A-Za-z0-9_-]{0,31})\b", re.I),
    re.compile(r"(?:^|\n)\s*You are ([A-Za-z0-9][A-Za-z0-9_-]{0,31})(?=[\s,.:]|$)"),
)


@contextlib.contextmanager
def _open_sqlite_readonly(path: Path):
    """Open a SQLite database read-only without mutating the source directory.

    WAL-mode databases that have been checkpointed and have no ``-shm`` file cannot be opened
    with plain ``mode=ro`` because SQLite tries to create ``-shm``; when there is no non-empty
    ``-wal`` sidecar, ``immutable=1`` reads them cleanly. When a non-empty ``-wal`` exists
    without ``-shm`` (or in a read-only directory), copy ``.db`` + ``-wal`` into a private
    temporary directory so WAL transactions are still read without touching the source.
    """
    resolved = Path(path).expanduser().resolve()
    wal = Path(str(resolved) + "-wal")
    shm = Path(str(resolved) + "-shm")
    has_wal = False
    has_shm = False
    is_wal_db = False
    try:
        has_wal = wal.is_file() and wal.stat().st_size > 0
        has_shm = shm.is_file()
        with resolved.open("rb") as fh:
            hdr = fh.read(20)
            is_wal_db = len(hdr) >= 20 and hdr[:16] == b"SQLite format 3\x00" and hdr[18:20] == b"\x02\x02"
    except OSError:
        pass
    def _open_immutable() -> sqlite3.Connection | None:
        imm_con = None
        try:
            imm_con = sqlite3.connect(resolved.as_uri() + "?mode=ro&immutable=1", uri=True, isolation_level=None)
            imm_con.execute("PRAGMA query_only=ON")
            imm_con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            return imm_con
        except sqlite3.DatabaseError:
            if imm_con is not None:
                imm_con.close()
            return None

    if is_wal_db and not has_wal:
        # Settled WAL database (no non-empty -wal sidecar): open directly with mode=ro&immutable=1
        # so SQLite never creates or deletes -wal/-shm sidecars. The probe catches immediate
        # header/schema errors, while History.fingerprint() detects concurrent writes.
        imm_con = _open_immutable()
        if imm_con is not None:
            try:
                yield imm_con
            finally:
                imm_con.close()
            return
    if is_wal_db and has_wal and not has_shm:
        # Active WAL without an existing -shm sidecar: opening in-place with mode=ro would create
        # -shm in the source directory (especially on Windows where chmod does not block writes).
        # Copy -wal BEFORE .db so a concurrent checkpoint leaves .db with the newer frames rather
        # than pairing an old .db with a truncated -wal; if -wal disappears (writer closed), open
        # as a settled immutable WAL instead of creating -shm via mode=ro.
        tmpdir = tempfile.TemporaryDirectory(prefix="tokenatlas-ag-")
        tmp_db = Path(tmpdir.name) / resolved.name
        copied = False
        try:
            shutil.copy2(wal, Path(str(tmp_db) + "-wal"))
            shutil.copy2(resolved, tmp_db)
            copied = True
        except OSError:
            tmpdir.cleanup()
            try:
                wal_still_present = wal.is_file() and wal.stat().st_size > 0
            except OSError:
                wal_still_present = False
            if not wal_still_present:
                imm_con = _open_immutable()
                if imm_con is not None:
                    try:
                        yield imm_con
                    finally:
                        imm_con.close()
                    return
        if copied:
            tmp_con = None
            try:
                tmp_con = sqlite3.connect(str(tmp_db), isolation_level=None)
                tmp_con.execute("PRAGMA query_only=ON")
                yield tmp_con
            finally:
                if tmp_con is not None:
                    tmp_con.close()
                tmpdir.cleanup()
            return
    con = None
    try:
        con = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, isolation_level=None)
        con.execute("PRAGMA query_only=ON")
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    except sqlite3.OperationalError as exc:
        if con is not None:
            con.close()
            con = None
        msg = str(exc).lower()
        code = getattr(exc, "sqlite_errorcode", None)
        is_lock = (
            (code is not None and (code & 0xFF) in (5, 6))
            or "locked" in msg
            or "busy" in msg
        )
        is_readonly_open = (
            (code is not None and (code & 0xFF) in (8, 10, 14))
            or any(k in msg for k in ("unable to open", "readonly", "read-only", "disk i/o error", "permission"))
        )
        if is_lock or not is_readonly_open:
            raise
        wal = Path(str(resolved) + "-wal")
        has_wal = False
        try:
            has_wal = wal.is_file() and wal.stat().st_size > 0
        except OSError:
            has_wal = False
        if has_wal:
            with tempfile.TemporaryDirectory(prefix="tokenatlas-ag-") as tmpdir:
                tmp_db = Path(tmpdir) / resolved.name
                shutil.copy2(wal, Path(str(tmp_db) + "-wal"))
                shutil.copy2(resolved, tmp_db)
                con = sqlite3.connect(str(tmp_db), isolation_level=None)
                try:
                    con.execute("PRAGMA query_only=ON")
                    yield con
                finally:
                    con.close()
            return
        con = sqlite3.connect(resolved.as_uri() + "?immutable=1", uri=True, isolation_level=None)
        try:
            con.execute("PRAGMA query_only=ON")
            yield con
        finally:
            con.close()
        return
    try:
        yield con
    finally:
        con.close()


def _pb_fields(data: bytes) -> list[tuple[int, int, object]]:
    """Decode one level of protobuf wire fields into ``(field_number, wire_type, value)``."""
    out: list[tuple[int, int, object]] = []
    i = 0
    n = len(data)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = data[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return out
        field_num = tag >> 3
        wire = tag & 7
        if field_num == 0:
            return out
        if wire == 0:
            val = 0
            shift = 0
            while i < n:
                b = data[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 70:
                    return out
            out.append((field_num, 0, val))
        elif wire == 1:
            if i + 8 > n:
                return out
            out.append((field_num, 1, struct.unpack("<Q", data[i:i + 8])[0]))
            i += 8
        elif wire == 2:
            ln = 0
            shift = 0
            while i < n:
                b = data[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 35:
                    return out
            if ln < 0 or i + ln > n:
                return out
            out.append((field_num, 2, data[i:i + ln]))
            i += ln
        elif wire == 5:
            if i + 4 > n:
                return out
            out.append((field_num, 5, struct.unpack("<I", data[i:i + 4])[0]))
            i += 4
        else:
            return out
    return out


def _pb_packed_varints(blob: bytes) -> list[int]:
    """Decode a packed repeated varint field."""
    values: list[int] = []
    i = 0
    n = len(blob)
    while i < n:
        val = 0
        shift = 0
        while i < n:
            b = blob[i]
            i += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 70:
                return values
        values.append(val)
    return values


def _pb_str(blob: object) -> str | None:
    if not isinstance(blob, (bytes, bytearray)):
        return None
    try:
        return bytes(blob).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _pb_timestamp(blob: object) -> datetime | None:
    """Decode a google.protobuf.Timestamp message ``{1: seconds, 2: nanos}``."""
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return None
    secs: int | None = None
    nanos = 0
    for f, w, v in _pb_fields(bytes(blob)):
        if f == 1 and w == 0 and isinstance(v, int):
            secs = v
        elif f == 2 and w == 0 and isinstance(v, int):
            nanos = v
    if secs is None or secs <= 0 or secs > 32503680000:
        return None
    try:
        return datetime.fromtimestamp(secs, tz=timezone.utc) + timedelta(microseconds=min(max(nanos, 0), 999_999_999) // 1000)
    except (OverflowError, OSError, ValueError):
        return None


def _uri_to_path(value: object) -> str | None:
    """Convert a ``file:///...`` workspace URI (or plain absolute path) to a local path string."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.startswith("file://"):
        parts = urlsplit(text)
        decoded = unquote(parts.path)
        if parts.netloc and parts.netloc != "localhost":
            decoded = f"//{parts.netloc}{decoded}"
        # Windows file:///C:/...
        if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":" and decoded[1].isalpha():
            decoded = decoded[1:]
        return _meta_text(decoded, limit=4096)
    return _meta_text(text, limit=4096)


def _antigravity_origin(
    trajectory_source: object = None,
    source_int: object = None,
    app_data_dir: object = None,
    root: Path | None = None,
) -> str:
    """Map Antigravity surface metadata to a canonical public origin token."""
    dir_name = None
    if isinstance(app_data_dir, str) and app_data_dir.strip():
        dir_name = re.split(r"[/\\]", app_data_dir.strip().rstrip("/\\"))[-1] or None
    bare_app = False
    for candidate in (trajectory_source, dir_name, root.name if root else None):
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        low = candidate.strip().lower()
        tokens = set(re.split(r"[^a-z0-9]+", low))
        if tokens & {"web", "cloud", "remote", "hub"}:
            return "antigravity-web"
        if tokens & {"sdk", "programmatic"}:
            return "antigravity-sdk"
        if tokens & {"ide", "vscode", "jetbrains", "extension", "editor"}:
            return "antigravity-ide"
        if "cascade_client" in low or tokens & {"app", "desktop", "jetski"}:
            return "antigravity-app"
        if tokens & {"cli", "agy"}:
            return "antigravity-cli"
        if low == "antigravity":
            bare_app = True
    if isinstance(source_int, int) and source_int in _AG_TRAJ_SOURCE_INT:
        return _AG_TRAJ_SOURCE_INT[source_int]
    if bare_app:
        return "antigravity-app"
    return "antigravity"


def _antigravity_slug(display: str) -> str:
    """Turn a display model name like ``Gemini 3.5 Flash`` into ``gemini-3.5-flash``
    (and Anthropic names like ``Claude Sonnet 5.5`` into ``claude-sonnet-5-5``)."""
    slug = re.sub(r"[^a-z0-9.]+", "-", display.strip().lower()).strip("-")
    if slug.startswith("claude-"):
        slug = slug.replace(".", "-")
    return slug or "unknown"


def _antigravity_model_and_effort(raw_model: object, display_model: object = None) -> tuple[str, str]:
    """Normalize Antigravity model id and effort level without inventing unrecorded values."""
    raw = _meta_text(raw_model) or ""
    display = _meta_text(display_model) or ""
    effort = "unknown"
    display_base = display
    if display:
        m = _AG_DISPLAY_EFFORT_RE.match(display)
        if m:
            display_base = m.group("name").strip()
            effort = m.group("effort").lower()
    model = raw
    if model.lower() in _AG_GENERIC_MODELS and display_base:
        model = _antigravity_slug(display_base)
    elif model:
        if model.lower().startswith(("gemini-", "claude-")):
            m = _AG_SUFFIX_EFFORT_RE.match(model)
            if m:
                model = m.group("name")
                if effort == "unknown":
                    effort = m.group("effort").lower()
    return (_meta_text(model, default="unknown"), effort)


def _antigravity_provider(model: str, used_claude: bool = False, used_non_gemini: bool = False) -> str:
    """Infer the model provider from the explicit model id first, falling back to Antigravity flags only when unknown.

    ``used_claude`` / ``used_non_gemini_model`` in Antigravity ``gen_metadata`` are conversation-level
    flags (true whenever *any* turn in the conversation used Claude/non-Gemini), so they must never
    override an explicit ``gemini-*`` or ``gpt-*`` model identifier on a per-call basis.
    """
    low = (model or "").strip().lower()
    if low == "antigravity-checkpoint" or low.startswith(("gemini", "gemma")):
        return "google"
    if low.startswith("claude"):
        return "anthropic"
    if low.startswith(("gpt-", "o1", "o3", "o4", "codex")):
        return "openai"
    if used_claude:
        return "anthropic"
    if low and low != "unknown" and not used_non_gemini:
        return "google"
    return "google" if not used_non_gemini and low != "unknown" else "unknown"


def _antigravity_valid_role(candidate: object) -> str | None:
    if not isinstance(candidate, str):
        return None
    role = candidate.strip().lower()
    if role.startswith("worker:"):
        role = role[7:]
    if not _AG_ROLE_RE.fullmatch(role) or role in _AG_ROLE_STOPWORDS:
        return None
    return role


def _antigravity_row_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "\n".join(x for k in ("text", "content", "message") if isinstance(x := value.get(k), str) and x)
    if isinstance(value, list):
        return "\n".join(t for item in value if (t := _antigravity_row_text(item)))
    return ""


def _antigravity_extract_role_from_text(text: str) -> str | None:
    """Extract a concrete swarm worker role slug from a SYSTEM_MESSAGE / USER_INPUT body."""
    if not isinstance(text, str) or not text.strip():
        return None
    sample = text[:4096]
    for pattern in _AG_ROLE_PATTERNS:
        m = pattern.search(sample)
        if m and (role := _antigravity_valid_role(m.group(1))):
            return role
    stripped = sample.lstrip()
    m = _AG_LEADING_MENTION_RE.match(stripped)
    if m and (role := _antigravity_valid_role(m.group(1))):
        return role
    for pattern in _AG_SECONDARY_ROLE_PATTERNS:
        m = pattern.search(stripped)
        if m and (role := _antigravity_valid_role(m.group(1))):
            return role
    return None


def _antigravity_role_from_transcript(app_dir: Path, cids: Iterable[str]) -> str | None:
    """Inspect the first SYSTEM_MESSAGE / USER_INPUT rows of sibling transcript.jsonl for a swarm role."""
    seen: set[str] = set()
    for cid in cids:
        if not cid or cid in seen:
            continue
        seen.add(cid)
        logs_dir = app_dir / "brain" / cid / ".system_generated" / "logs"
        tf = logs_dir / "transcript.jsonl"
        if not tf.is_file():
            tf = logs_dir / "transcript_full.jsonl"
        if not tf.is_file():
            continue
        checked = 0
        bytes_read = 0
        try:
            with tf.open("r", encoding="utf-8", errors="replace") as handle:
                for line_no, raw in enumerate(handle):
                    if line_no >= 25 or checked >= 6 or bytes_read >= 131072:
                        break
                    bytes_read += len(raw)
                    try:
                        row = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if row.get("type") not in ("SYSTEM_MESSAGE", "USER_INPUT") and row.get("source") != "SYSTEM":
                        continue
                    checked += 1
                    body = (
                        _antigravity_row_text(row.get("content"))
                        or _antigravity_row_text(row.get("message"))
                        or _antigravity_row_text(row.get("text"))
                    )
                    if role := _antigravity_extract_role_from_text(body):
                        return f"worker:{role}"
        except OSError:
            continue
    return None


def _antigravity_resolve_agent(
    session_agent: str | None,
    summary_agent: str | None,
    parent_session: str | None,
    app_dir: Path,
    cids: Iterable[str],
    transcript_role: str | None = None,
) -> str:
    """Resolve an Antigravity session's agent label, deriving concrete swarm worker roles (`worker:<role>`)."""
    sa_low = (session_agent or "").strip().lower()
    is_subagent = bool(parent_session) or sa_low in ("worker", "subagent")
    if not is_subagent:
        return session_agent or summary_agent or "main"
    if session_agent and sa_low not in _AG_GENERIC_AGENTS:
        return session_agent
    if isinstance(summary_agent, str) and summary_agent.strip():
        sum_low = summary_agent.strip().lower()
        if sum_low not in _AG_GENERIC_AGENTS and sum_low != "main":
            if sum_low.startswith("worker:"):
                if role := _antigravity_valid_role(sum_low):
                    return f"worker:{role}"
            elif role := _antigravity_valid_role(sum_low):
                return f"worker:{role}"
            return summary_agent.strip()
    if transcript_role:
        return f"worker:{transcript_role}"
    if from_file := _antigravity_role_from_transcript(app_dir, cids):
        return from_file
    return "worker"


def _antigravity_limit_quota(text: str, event_ts: datetime | None = None) -> dict | None:
    """Return a rejected quota dict when an Antigravity error reports quota/rate exhaustion."""
    low = text.lower()
    if not (
        "resource_exhausted" in low
        or "resourceexhausted" in low
        or ("quota" in low and ("429" in low or "reached" in low or "exceeded" in low or "exhausted" in low))
        or ("usage limit" in low and ("429" in low or "reached" in low or "exceeded" in low))
    ):
        return None
    resets = None
    m = _AG_RESET_ISO_RE.search(text)
    if m:
        ts = parse_iso_timestamp(m.group(1))
        if ts is not None:
            resets = ts.astimezone(timezone.utc).isoformat()
    elif event_ts is not None:
        rm = _AG_RESET_REL_RE.search(text)
        if rm and any(rm.group(k) for k in ("d", "h", "m", "s")):
            delta = timedelta(
                days=int(rm.group("d") or 0),
                hours=int(rm.group("h") or 0),
                minutes=int(rm.group("m") or 0),
                seconds=int(rm.group("s") or 0),
            )
            if delta.total_seconds() > 0:
                resets = (event_ts.astimezone(timezone.utc) + delta).isoformat()
    reached = "quota_exhausted"
    window_minutes = None
    window_slot = None
    if _AG_FIVE_HOUR_RE.search(low):
        reached = "five_hour"
        window_minutes = 300
        window_slot = "five_hour"
    elif _AG_WEEKLY_RE.search(low):
        reached = "weekly"
        window_minutes = 10080
        window_slot = "seven_day"
    elif "individual quota" in low:
        reached = "individual_quota"
    elif "daily" in low:
        reached = "daily"
    if "third-party" in low or "third party" in low:
        limit_id = "third_party"
    elif _AG_GEMINI_LIMIT_RE.search(low):
        limit_id = "gemini"
    else:
        limit_id = None
    windows = (
        [{"slot": window_slot, "minutes": window_minutes, "used_percent": 100, "resets_at": resets}]
        if window_minutes is not None
        else []
    )
    return {
        "status": "rejected",
        "reached": reached,
        "limit_id": limit_id,
        "plan_type": None,
        "resets_at": resets,
        "windows": windows,
    }


def _antigravity_parse_usage_msg(blob: bytes) -> dict | None:
    """Decode an Antigravity ``ModelUsage`` protobuf message."""
    model_enum: int | None = None
    fresh_input: int | None = None
    output: int | None = None
    cache_read: int | None = None
    reasoning: int | None = None
    non_reasoning_output: int | None = None
    response_id: str | None = None
    for f, w, v in _pb_fields(blob):
        if w == 0 and isinstance(v, int):
            if f == 1:
                model_enum = v
            elif f == 2:
                fresh_input = v
            elif f == 3:
                output = v
            elif f == 5:
                cache_read = v
            elif f == 9:
                reasoning = v
            elif f == 10:
                non_reasoning_output = v
        elif w == 2 and f in (11, 7, 12) and response_id is None:
            txt = _pb_str(v)
            if txt:
                response_id = _meta_text(txt)
    if fresh_input is None and output is None and cache_read is None and reasoning is None:
        return None
    if output is None and (reasoning is not None or non_reasoning_output is not None):
        output = (reasoning or 0) + (non_reasoning_output or 0)
    return {
        "model_enum": model_enum,
        "fresh_input": fresh_input,
        "cache_read": cache_read,
        "output": output,
        "reasoning": reasoning,
        "response_id": response_id,
    }


def _antigravity_app_dir(path: Path) -> Path:
    """Resolve the enclosing Antigravity app-data dir for a ``.db`` or ``transcript[_full].jsonl`` path."""
    p = Path(path).expanduser().resolve()
    if p.suffix == ".db" and p.parent.name == "conversations":
        return p.parent.parent
    if p.name in ("transcript.jsonl", "transcript_full.jsonl") and p.parent.name == "logs" and p.parent.parent.name == ".system_generated":
        # <app_dir>/brain/<cid>/.system_generated/logs/transcript[_full].jsonl
        if p.parent.parent.parent.parent.name == "brain":
            return p.parent.parent.parent.parent.parent
    return p.parent


def _antigravity_root_metadata(app_dir: Path) -> dict[str, dict]:
    """Read optional sibling ``conversation_summaries.db`` and ``cache/last_conversations.json`` for one root."""
    meta: dict[str, dict] = {}
    summary_db = app_dir / "conversation_summaries.db"
    if summary_db.is_file():
        try:
            with _open_sqlite_readonly(summary_db) as con:
                cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)")}
                if "conversation_id" in cols:
                    wanted = [c for c in ("conversation_id", "title", "workspace_uris", "source",
                                          "parent_conversation_id", "agent_name", "app_data_dir") if c in cols]
                    for row in con.execute(f"SELECT {','.join(wanted)} FROM conversation_summaries"):
                        item = dict(zip(wanted, row))
                        cid = _meta_text(item.get("conversation_id"))
                        if not cid:
                            continue
                        cwd = None
                        uris = item.get("workspace_uris")
                        if isinstance(uris, str) and uris.strip():
                            try:
                                parsed = json.loads(uris)
                                if isinstance(parsed, list) and parsed:
                                    cwd = _uri_to_path(parsed[0])
                            except ValueError:
                                cwd = _uri_to_path(uris)
                        meta[cid] = {
                            "title": _meta_text(item.get("title")),
                            "cwd": cwd,
                            "source": _meta_text(item.get("source")),
                            "parent_session": _meta_text(item.get("parent_conversation_id")),
                            "agent": _meta_text(item.get("agent_name")),
                            "app_data_dir": _meta_text(item.get("app_data_dir")),
                        }
        except (sqlite3.Error, OSError):
            pass
    last_conv = app_dir / "cache" / "last_conversations.json"
    if last_conv.is_file():
        try:
            mapping = json.loads(last_conv.read_text(encoding="utf-8"))
            if isinstance(mapping, dict):
                for folder, cid in mapping.items():
                    cid_text = _meta_text(cid)
                    cwd = _uri_to_path(folder)
                    if cid_text and cwd:
                        entry = meta.setdefault(cid_text, {})
                        if not entry.get("cwd"):
                            entry["cwd"] = cwd
        except (OSError, ValueError, TypeError):
            pass
    return meta


def antigravity_sources(root: Path, onerror=None) -> list[Path]:
    """Discover Antigravity conversation sources under ``root``, preferring ``conversations/<cid>.db``
    over ``brain/<cid>/.system_generated/logs/transcript.jsonl`` so one conversation is never counted twice.
    """
    root = Path(root).expanduser()
    if root.is_file():
        return [root] if root.suffix == ".db" or root.name == "transcript.jsonl" else []
    if not root.is_dir():
        return []
    by_cid: dict[str, Path] = {}
    extra: list[Path] = []

    def _scan_convs(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            if onerror:
                onerror(exc)
            return
        for entry in entries:
            if entry.is_file() and entry.suffix == ".db" and entry.name != "conversation_summaries.db":
                by_cid[entry.stem] = entry

    def _scan_brain(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            if onerror:
                onerror(exc)
            return
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                tf = entry / ".system_generated" / "logs" / "transcript.jsonl"
                if tf.is_file() and entry.name not in by_cid:
                    by_cid[entry.name] = tf
            except OSError as exc:
                if onerror:
                    onerror(exc)

    convs_dir = root / "conversations"
    brain_dir = root / "brain"
    try:
        has_convs = convs_dir.is_dir()
        has_brain = brain_dir.is_dir()
    except OSError as exc:
        if onerror:
            onerror(exc)
        return []
    if has_convs or has_brain:
        if has_convs:
            _scan_convs(convs_dir)
        if has_brain:
            _scan_brain(brain_dir)
    elif root.name == "conversations":
        _scan_convs(root)
    elif root.name == "brain":
        _scan_brain(root)
    else:
        # Generic directory (e.g. a spool or test fixture with direct .db or nested transcript.jsonl files).
        for directory, _, names in os.walk(root, onerror=onerror):
            dpath = Path(directory)
            for name in sorted(names):
                p = dpath / name
                if name.endswith(".db") and name != "conversation_summaries.db":
                    by_cid[p.stem] = p
                elif name == "transcript.jsonl":
                    cid = p.parent.parent.parent.name if p.parent.name == "logs" and p.parent.parent.name == ".system_generated" else p.parent.name
                    if cid not in by_cid:
                        by_cid[cid] = p
                    elif by_cid[cid].suffix != ".db":
                        extra.append(p)
    return sorted([*by_cid.values(), *extra])


def _antigravity_from_db(
    db_path: Path,
    start: datetime,
    end: datetime,
    summaries: dict[str, dict],
    diagnostics: dict,
) -> list[AttributionRecord]:
    """Read one Antigravity ``conversations/<cid>.db`` SQLite file."""
    app_dir = _antigravity_app_dir(db_path)
    default_cid = db_path.stem
    with _open_sqlite_readonly(db_path) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "steps" not in tables and "gen_metadata" not in tables:
            diagnostics["schema_errors"] += 1
            diagnostics.setdefault("notes", []).append("missing steps/gen_metadata tables")
            return []
        cascade_id = default_cid
        source_int: int | None = None
        if "trajectory_meta" in tables:
            row = con.execute("SELECT cascade_id, source FROM trajectory_meta LIMIT 1").fetchone()
            if row:
                cascade_id = _meta_text(row[0], default=default_cid)
                source_int = row[1] if isinstance(row[1], int) else None

        cwd: str | None = None
        session_started_at: datetime | None = None
        parent_session: str | None = None
        if "trajectory_metadata_blob" in tables:
            row = con.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main' LIMIT 1").fetchone()
            if row and isinstance(row[0], (bytes, bytearray)):
                for f, w, v in _pb_fields(bytes(row[0])):
                    if f == 1 and w == 2 and isinstance(v, bytes) and cwd is None:
                        for wf, ww, wv in _pb_fields(v):
                            if wf in (1, 2) and ww == 2:
                                cwd = _uri_to_path(_pb_str(wv))
                                if cwd:
                                    break
                    elif f == 2 and w == 2 and session_started_at is None:
                        session_started_at = _pb_timestamp(v)
                    elif f == 5 and w == 2 and parent_session is None:
                        parent_session = _meta_text(_pb_str(v))
                    elif f == 7 and w == 2 and cwd is None:
                        cwd = _uri_to_path(_pb_str(v))

        # Parse gen_metadata: model, effort, usage, response_id, step_indices, subagent/source kv, errors.
        gm_by_response: dict[str, dict] = {}
        gm_by_step: dict[int, dict] = {}
        enum_models: dict[int, tuple[str, str]] = {}
        gm_list: list[dict] = []
        session_traj_source: str | None = None
        session_agent: str | None = None
        if "gen_metadata" in tables:
            for gm_idx, blob in con.execute("SELECT idx, data FROM gen_metadata ORDER BY idx"):
                if not isinstance(blob, (bytes, bytearray)):
                    continue
                step_indices: list[int] = []
                exec_id: str | None = None
                gen_msgs: list[bytes] = []
                for f, w, v in _pb_fields(bytes(blob)):
                    if f == 2 and w == 2 and isinstance(v, bytes):
                        step_indices.extend(_pb_packed_varints(v))
                    elif f == 2 and w == 0 and isinstance(v, int):
                        step_indices.append(v)
                    elif f == 4 and w == 2:
                        exec_id = _meta_text(_pb_str(v))
                    elif f == 1 and w == 2 and isinstance(v, bytes):
                        gen_msgs.append(v)
                for msg_pos, msg in enumerate(gen_msgs):
                    model_enum: int | None = None
                    raw_model: str | None = None
                    display_model: str | None = None
                    usage: dict | None = None
                    kv: dict[str, str] = {}
                    errors: list[str] = []
                    for mf, mw, mv in _pb_fields(msg):
                        if mf == 3 and mw == 0 and isinstance(mv, int):
                            model_enum = mv
                        elif mf == 4 and mw == 2 and isinstance(mv, bytes):
                            usage = _antigravity_parse_usage_msg(mv)
                        elif mf == 17 and mw == 2 and isinstance(mv, bytes):
                            for ef, ew, ev in _pb_fields(mv):
                                if ef == 3 and ew == 2:
                                    err_txt = _pb_str(ev)
                                    if err_txt:
                                        errors.append(err_txt)
                        elif mf == 19 and mw == 2:
                            raw_model = _meta_text(_pb_str(mv))
                        elif mf == 20 and mw == 2 and isinstance(mv, bytes):
                            k = v_str = None
                            for kf, kw, kv_val in _pb_fields(mv):
                                if kf == 1 and kw == 2:
                                    k = _pb_str(kv_val)
                                elif kf == 2 and kw == 2:
                                    v_str = _pb_str(kv_val)
                            if k and v_str is not None:
                                kv[k] = v_str
                        elif mf == 21 and mw == 2:
                            display_model = _meta_text(_pb_str(mv))
                    model, effort = _antigravity_model_and_effort(raw_model, display_model)
                    if model_enum is not None and model != "unknown":
                        enum_models[model_enum] = (model, effort)
                    if kv.get("parent_cascade_id") and not parent_session:
                        parent_session = _meta_text(kv["parent_cascade_id"])
                    if kv.get("trajectory_source") and not session_traj_source:
                        session_traj_source = _meta_text(kv["trajectory_source"])
                    if kv.get("subagent_type") and not session_agent:
                        session_agent = _meta_text(kv["subagent_type"])
                    info = {
                        "gm_idx": gm_idx,
                        "msg_pos": msg_pos,
                        "gm_key": (gm_idx, msg_pos),
                        "step_indices": step_indices,
                        "exec_id": exec_id,
                        "model_enum": model_enum,
                        "model": model,
                        "effort": effort,
                        "usage": usage,
                        "kv": kv,
                        "errors": errors,
                    }
                    gm_list.append(info)
                    if usage and usage.get("response_id"):
                        gm_by_response[usage["response_id"]] = info
                    for sidx in step_indices:
                        gm_by_step.setdefault(sidx, info)

        # Parse steps for timestamps, turn boundaries, and step-level ModelUsage (covers step_type 15 & 23).
        step_rows: list[dict] = []
        step_ts_map: dict[int, datetime] = {}
        current_turn: str | None = None
        if "steps" in tables:
            for sidx, stype, status, smeta in con.execute("SELECT idx, step_type, status, metadata FROM steps ORDER BY idx"):
                created_at = completed_at = None
                step_usage: dict | None = None
                step_exec_id: str | None = None
                step_model_enum: int | None = None
                if isinstance(smeta, (bytes, bytearray)):
                    for f, w, v in _pb_fields(bytes(smeta)):
                        if f == 1 and w == 2 and created_at is None:
                            created_at = _pb_timestamp(v)
                        elif f in (8, 7, 6) and w == 2 and completed_at is None:
                            completed_at = _pb_timestamp(v)
                        elif f == 9 and w == 2 and isinstance(v, bytes):
                            step_usage = _antigravity_parse_usage_msg(v)
                        elif f == 11 and w == 0 and isinstance(v, int):
                            step_model_enum = v
                        elif f == 12 and w == 2 and step_exec_id is None:
                            step_exec_id = _meta_text(_pb_str(v))
                ts = completed_at or created_at
                if ts is not None:
                    step_ts_map[sidx] = ts
                    if session_started_at is None or ts < session_started_at:
                        session_started_at = ts
                # USER_INPUT steps: 14 (legacy/CLI) and 101 (App 2.0)
                if stype in (14, 101):
                    current_turn = step_exec_id or f"step:{sidx}"
                step_rows.append({
                    "idx": sidx,
                    "step_type": stype,
                    "status": status,
                    "ts": ts,
                    "usage": step_usage,
                    "exec_id": step_exec_id,
                    "model_enum": step_model_enum,
                    "turn_id": current_turn or step_exec_id,
                })

    # Enrich with conversation_summaries.db / cache metadata
    summary = summaries.get(cascade_id) or summaries.get(default_cid) or {}
    if not cwd and summary.get("cwd"):
        cwd = summary["cwd"]
    if not parent_session and summary.get("parent_session"):
        parent_session = summary["parent_session"]
    if parent_session == cascade_id:
        parent_session = None
    agent = _antigravity_resolve_agent(
        session_agent=session_agent,
        summary_agent=summary.get("agent"),
        parent_session=parent_session,
        app_dir=app_dir,
        cids=(cascade_id, default_cid),
    )
    origin = _antigravity_origin(
        trajectory_source=session_traj_source or summary.get("source"),
        source_int=source_int,
        app_data_dir=summary.get("app_data_dir"),
        root=app_dir,
    )
    thread_kind = "subagent" if parent_session else "main"
    project = _project_name(cwd)
    project_id = cwd or "unknown"

    records: list[AttributionRecord] = []
    seen_call_ids: set[str] = set()
    seen_gm_keys: set[tuple[int, int]] = set()

    def _emit_usage(usage: dict, ts: datetime, call_id: str, synthetic: bool,
                    model: str, effort: str, turn_id: str | None, kv: dict) -> None:
        fresh = _nonnegative_int(usage.get("fresh_input"))
        cache_read = _nonnegative_int(usage.get("cache_read"))
        output = _nonnegative_int(usage.get("output"))
        reasoning = _nonnegative_int(usage.get("reasoning"))
        if fresh + cache_read + output <= 0:
            return
        if call_id in seen_call_ids:
            return
        seen_call_ids.add(call_id)
        if not (start <= ts < end):
            return
        used_claude = str(kv.get("used_claude", "")).lower() == "true"
        used_non_gemini = str(kv.get("used_non_gemini_model", "")).lower() == "true"
        provider = _antigravity_provider(model, used_claude=used_claude, used_non_gemini=used_non_gemini)
        raw_usage = {
            "input_tokens": fresh,
            "cache_read_input_tokens": cache_read,
            "cache_write_input_tokens": 0,
            "output_tokens": output,
        }
        if usage.get("reasoning") is not None:
            raw_usage["reasoning_output_tokens"] = reasoning
        records.append(AttributionRecord(
            harness="antigravity",
            provider=provider,
            timestamp=ts,
            session_id=cascade_id,
            call_id=call_id,
            model=model,
            effort=effort,
            project=project,
            project_id=project_id,
            cwd=cwd,
            entrypoint=origin,
            thread_kind=thread_kind,
            agent=agent,
            fresh_input=fresh,
            cache_read=cache_read,
            cache_write=0,
            output=output,
            reasoning=reasoning,
            turn_id=turn_id,
            turn_confidence="observed" if turn_id else "absent",
            parent_session_id=parent_session,
            session_started_at=session_started_at,
            raw_usage=raw_usage,
            id_synthetic=synthetic,
        ))

    # 1. Emit from steps carrying ModelUsage (gives exact timestamp + turn_id; enriched from gen_metadata).
    for srow in step_rows:
        usage = srow["usage"]
        if not usage:
            continue
        rid = usage.get("response_id")
        gm = gm_by_response.get(rid) if rid else None
        if gm is None:
            cand = gm_by_step.get(srow["idx"])
            if cand is not None:
                cand_rid = (cand.get("usage") or {}).get("response_id")
                if not rid or not cand_rid or cand_rid == rid:
                    gm = cand
        if gm is not None:
            first_claim = gm["gm_key"] not in seen_gm_keys
            seen_gm_keys.add(gm["gm_key"])
            model, effort = gm["model"], gm["effort"]
            kv = gm["kv"]
            if gm.get("usage") and (first_claim or (rid and gm["usage"].get("response_id") == rid)):
                # Merge any missing fields from gen_metadata usage only for the first step claiming this entry
                for k in ("fresh_input", "cache_read", "output", "reasoning", "response_id"):
                    if usage.get(k) is None and gm["usage"].get(k) is not None:
                        usage[k] = gm["usage"][k]
                rid = usage.get("response_id")
        else:
            en = usage.get("model_enum") or srow.get("model_enum")
            model, effort = enum_models.get(en, ("unknown", "unknown"))
            kv = {}
        if model == "unknown" and srow["step_type"] == 23:
            model = "antigravity-checkpoint"
        ts = srow["ts"]
        if ts is None:
            diagnostics["unparsed_usage_lines"] += 1
            continue
        call_id = rid or f"{cascade_id}:step:{srow['idx']}"
        _emit_usage(usage, ts, call_id, False, model, effort, srow["turn_id"], kv)

    # 2. Emit any gen_metadata entries not linked to a step (e.g. usage recorded only in gen_metadata, or 429 limit errors).
    for gm in gm_list:
        ts = None
        for sidx in gm["step_indices"]:
            if sidx in step_ts_map:
                ts = step_ts_map[sidx]
                break
        if ts is None:
            last_idx = gm["kv"].get("last_step_index")
            if last_idx is not None:
                try:
                    li = int(last_idx)
                    if li in step_ts_map:
                        ts = step_ts_map[li]
                    else:
                        earlier = [step_ts_map[k] for k in step_ts_map if k <= li]
                        if earlier:
                            ts = max(earlier)
                except (ValueError, TypeError):
                    pass
        usage_ts = ts if ts is not None else session_started_at
        err_ts = ts if ts is not None else (max(step_ts_map.values()) if step_ts_map else session_started_at)
        if gm["gm_key"] not in seen_gm_keys and gm["usage"] and usage_ts is not None:
            usage = gm["usage"]
            rid = usage.get("response_id")
            suffix = str(gm["gm_idx"]) if gm["msg_pos"] == 0 else f"{gm['gm_idx']}:{gm['msg_pos']}"
            call_id = rid or f"{cascade_id}:gm:{suffix}"
            _emit_usage(usage, usage_ts, call_id, False, gm["model"], gm["effort"], gm["exec_id"], gm["kv"])
        # Check for quota-exhausted (429) rejections without usage.
        if gm["errors"] and err_ts is not None and start <= err_ts < end:
            quota = None
            for err_txt in gm["errors"]:
                quota = _antigravity_limit_quota(err_txt, event_ts=err_ts)
                if quota is not None:
                    break
            if quota is not None:
                suffix = str(gm["gm_idx"]) if gm["msg_pos"] == 0 else f"{gm['gm_idx']}:{gm['msg_pos']}"
                lim_id = f"{cascade_id}:limit:gm:{suffix}"
                if lim_id not in seen_call_ids:
                    seen_call_ids.add(lim_id)
                    kv = gm["kv"]
                    used_claude = str(kv.get("used_claude", "")).lower() == "true"
                    used_non_gemini = str(kv.get("used_non_gemini_model", "")).lower() == "true"
                    records.append(AttributionRecord(
                        harness="antigravity",
                        provider=_antigravity_provider(gm["model"], used_claude=used_claude, used_non_gemini=used_non_gemini),
                        timestamp=err_ts,
                        session_id=cascade_id,
                        call_id=lim_id,
                        model=gm["model"],
                        effort=gm["effort"],
                        project=project,
                        project_id=project_id,
                        cwd=cwd,
                        entrypoint=origin,
                        thread_kind=thread_kind,
                        agent=agent,
                        fresh_input=0,
                        cache_read=0,
                        cache_write=0,
                        output=0,
                        reasoning=0,
                        turn_id=gm["exec_id"],
                        turn_confidence="observed" if gm["exec_id"] else "absent",
                        parent_session_id=parent_session,
                        session_started_at=session_started_at,
                        raw_usage={},
                        id_synthetic=False,
                        quota=quota,
                    ))

    return records


def _antigravity_from_transcript(
    path: Path,
    start: datetime,
    end: datetime,
    summaries: dict[str, dict],
    diagnostics: dict,
    strict: bool = False,
) -> list[AttributionRecord]:
    """Read one Antigravity ``brain/<cid>/.system_generated/logs/transcript.jsonl`` file."""
    app_dir = _antigravity_app_dir(path)
    if path.parent.name == "logs" and path.parent.parent.name == ".system_generated":
        cid = _meta_text(path.parent.parent.parent.name, default=path.stem)
    else:
        cid = _meta_text(path.parent.name, default=path.stem)
    summary = summaries.get(cid) or {}
    cwd = summary.get("cwd")
    parent_session = summary.get("parent_session")
    if parent_session == cid:
        parent_session = None
    summary_agent = summary.get("agent")
    detected_role: str | None = None
    role_rows_checked = 0
    agent = _antigravity_resolve_agent(
        session_agent=None,
        summary_agent=summary_agent,
        parent_session=parent_session,
        app_dir=app_dir,
        cids=(),
    )
    origin = _antigravity_origin(
        trajectory_source=summary.get("source"),
        app_data_dir=summary.get("app_data_dir"),
        root=app_dir,
    )
    thread_kind = "subagent" if parent_session else "main"

    records: list[AttributionRecord] = []
    current_turn: str | None = None
    session_started_at: datetime | None = None
    seen_ids: set[str] = set()
    for _, row in _read_json_lines(path, strict=strict):
        if not isinstance(row, dict):
            continue
        ts = parse_iso_timestamp(row.get("created_at") or row.get("timestamp"))
        if ts is not None and (session_started_at is None or ts < session_started_at):
            session_started_at = ts
        # Optional metadata carried by digested/web transcripts
        row_origin = _meta_text(row.get("origin"))
        if row_origin:
            origin = _antigravity_origin(trajectory_source=row_origin, root=app_dir)
        row_cwd = _uri_to_path(row.get("cwd"))
        if row_cwd and not cwd:
            cwd = row_cwd
        row_parent = _meta_text(row.get("parent_conversation_id") or row.get("parent_session_id"))
        if row_parent and row_parent != cid and not parent_session:
            parent_session = row_parent
            thread_kind = "subagent"
            agent = _antigravity_resolve_agent(
                session_agent=None,
                summary_agent=summary_agent,
                parent_session=parent_session,
                app_dir=app_dir,
                cids=(),
                transcript_role=detected_role,
            )
        row_type = row.get("type")
        if (row_type in ("SYSTEM_MESSAGE", "USER_INPUT") or row.get("source") == "SYSTEM") and detected_role is None and role_rows_checked < 6:
            role_rows_checked += 1
            body = (
                _antigravity_row_text(row.get("content"))
                or _antigravity_row_text(row.get("message"))
                or _antigravity_row_text(row.get("text"))
            )
            if found_role := _antigravity_extract_role_from_text(body):
                detected_role = found_role
                if parent_session:
                    agent = _antigravity_resolve_agent(
                        session_agent=None,
                        summary_agent=summary_agent,
                        parent_session=parent_session,
                        app_dir=app_dir,
                        cids=(),
                        transcript_role=detected_role,
                    )
        step_index = row.get("step_index")
        if row_type == "USER_INPUT" and row.get("source") in ("USER_EXPLICIT", "USER", None):
            current_turn = _meta_text(row.get("turn_id")) or (f"step:{step_index}" if step_index is not None else None)
            continue
        if row_type == "ERROR_MESSAGE":
            err_txt = str(row.get("error") or row.get("content") or "")
            quota = _antigravity_limit_quota(err_txt, event_ts=ts)
            if quota is not None and ts is not None and start <= ts < end:
                lim_id = f"{cid}:limit:step:{step_index}" if step_index is not None else f"{cid}:limit:{_stable_hash({'ts': ts.isoformat(), 'err': err_txt[:80]})}"
                if lim_id not in seen_ids:
                    seen_ids.add(lim_id)
                    model, effort = _antigravity_model_and_effort(row.get("model"))
                    records.append(AttributionRecord(
                        harness="antigravity",
                        provider=_antigravity_provider(model),
                        timestamp=ts,
                        session_id=cid,
                        call_id=lim_id,
                        model=model,
                        effort=effort,
                        project=_project_name(cwd),
                        project_id=cwd or "unknown",
                        cwd=cwd,
                        entrypoint=origin,
                        thread_kind=thread_kind,
                        agent=agent,
                        fresh_input=0,
                        cache_read=0,
                        cache_write=0,
                        output=0,
                        reasoning=0,
                        turn_id=current_turn,
                        turn_confidence="observed" if current_turn else "absent",
                        parent_session_id=parent_session,
                        session_started_at=session_started_at,
                        raw_usage={},
                        id_synthetic=False,
                        quota=quota,
                    ))
            continue
        if row_type != "PLANNER_RESPONSE":
            continue
        has_usage = any(k in row for k in ("input_tokens", "cache_read_tokens", "output_tokens", "cache_write_tokens"))
        if not has_usage:
            continue
        if ts is None:
            diagnostics["unparsed_usage_lines"] += 1
            continue
        fresh = _numeric_token(row.get("input_tokens"))
        cache_read = _numeric_token(row.get("cache_read_tokens"))
        cache_write = _numeric_token(row.get("cache_write_tokens"))
        output = _numeric_token(row.get("output_tokens"))
        reasoning = _numeric_token(row.get("reasoning_tokens"))
        if fresh is None and cache_read is None and output is None:
            diagnostics["unparsed_usage_lines"] += 1
            continue
        fi = int(fresh or 0)
        cr = int(cache_read or 0)
        cw = int(cache_write or 0)
        out = int(output or 0)
        reas = int(reasoning or 0)
        if fi + cr + cw + out <= 0:
            continue
        raw_id = _meta_text(row.get("response_id") or row.get("request_id"))
        if raw_id:
            call_id, synthetic = raw_id, False
        elif step_index is not None:
            call_id, synthetic = f"{cid}:step:{step_index}", False
        else:
            call_id = "synthetic:" + _stable_hash({"session": cid, "ts": ts.isoformat(), "in": fi, "cr": cr, "out": out})
            synthetic = True
        if call_id in seen_ids:
            continue
        seen_ids.add(call_id)
        if not (start <= ts < end):
            continue
        model, effort = _antigravity_model_and_effort(row.get("model"), row.get("display_model"))
        raw_usage = {
            "input_tokens": fi,
            "cache_read_input_tokens": cr,
            "cache_write_input_tokens": cw,
            "output_tokens": out,
        }
        if reasoning is not None:
            raw_usage["reasoning_output_tokens"] = reas
        records.append(AttributionRecord(
            harness="antigravity",
            provider=_antigravity_provider(model),
            timestamp=ts,
            session_id=cid,
            call_id=call_id,
            model=model,
            effort=effort,
            project=_project_name(cwd),
            project_id=cwd or "unknown",
            cwd=cwd,
            entrypoint=origin,
            thread_kind=thread_kind,
            agent=agent,
            fresh_input=fi,
            cache_read=cr,
            cache_write=cw,
            output=out,
            reasoning=reas,
            turn_id=current_turn,
            turn_confidence="observed" if current_turn else "absent",
            parent_session_id=parent_session,
            session_started_at=session_started_at,
            raw_usage=raw_usage,
            id_synthetic=synthetic,
        ))
    return records


def collect_antigravity(
    root: Path,
    start: datetime,
    end: datetime,
    paths: Iterable[Path] | None = None,
    strict: bool = False,
    diagnostics: dict | None = None,
) -> list[AttributionRecord]:
    """Collect per-request usage from an Antigravity app-data directory (App, CLI, IDE, Web, SDK).

    Reads ``conversations/<cid>.db`` (preferred: carries reasoning tokens, response IDs, workspace
    URIs, subagent links, and 429 quota rejections) and falls back to
    ``brain/<cid>/.system_generated/logs/transcript.jsonl`` when no conversation database exists.
    Enriches project/parent/surface metadata from sibling ``conversation_summaries.db`` and
    ``cache/last_conversations.json`` when present.
    """
    diagnostics = {} if diagnostics is None else diagnostics
    for key in ("malformed_lines", "unparsed_usage_lines", "schema_errors", "stale_parser", "orphan_rows", "checks_skipped"):
        diagnostics.setdefault(key, 0)
    target_paths = list(paths) if paths is not None else antigravity_sources(root)
    summary_cache: dict[Path, dict[str, dict]] = {}
    records: list[AttributionRecord] = []
    for path in target_paths:
        app_dir = _antigravity_app_dir(path)
        if app_dir not in summary_cache:
            summary_cache[app_dir] = _antigravity_root_metadata(app_dir)
        summaries = summary_cache[app_dir]
        if path.suffix == ".db":
            records.extend(_antigravity_from_db(path, start, end, summaries, diagnostics))
        elif path.name == "transcript.jsonl":
            records.extend(_antigravity_from_transcript(path, start, end, summaries, diagnostics, strict=strict))
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))


# --- Standalone Gemini CLI collector (TOKEN-284) ------------------------------------------------------------------------

def _is_antigravity_path(path: Path) -> bool:
    """True when any path component belongs to an Antigravity data dir (never double-count under ~/.gemini)."""
    return any(part.lower().startswith("antigravity") for part in path.parts)


def gemini_sources(root: Path, onerror=None) -> list[Path]:
    """Discover standalone Gemini CLI ``session-*.json`` chat logs under ``root``.

    Expected layouts:
    - ``~/.gemini`` -> ``tmp/*/chats/session-*.json``
    - ``~/.gemini/tmp`` -> ``*/chats/session-*.json``
    - ``<dir>/chats`` -> ``session-*.json``
    - Direct ``session-*.json`` file

    Strictly excludes any path containing a component starting with ``antigravity``
    (case-insensitive) so Antigravity transcripts/DBs are never double-counted.
    """
    root = Path(root).expanduser()
    if _is_antigravity_path(root):
        return []
    if root.is_file():
        return [root] if root.suffix == ".json" and root.name.startswith("session-") else []
    if not root.is_dir():
        return []
    found: set[Path] = set()
    for directory, dirnames, names in os.walk(root, onerror=onerror):
        dirnames[:] = sorted(d for d in dirnames if not d.lower().startswith("antigravity"))
        dpath = Path(directory)
        if _is_antigravity_path(dpath):
            continue
        for name in sorted(names):
            if name.startswith("session-") and name.endswith(".json"):
                candidate = dpath / name
                if candidate.parent.name == "chats" or dpath == root:
                    found.add(candidate)
    return sorted(found)


def _gemini_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _gemini_usage(tokens: object) -> tuple[dict, int, int, int, int, int] | None:
    """Normalize Gemini CLI / Gemini API token counts into TokenAtlas semantics.

    Gemini API semantics (https://ai.google.dev/gemini-api/docs/tokens):
    - ``promptTokenCount`` (Gemini CLI: ``input``) **includes** ``cachedContentTokenCount`` (``cached``).
      Therefore ``fresh_input = max(0, promptTokenCount - cachedContentTokenCount)``.
    - ``thoughtsTokenCount`` (Gemini CLI: ``thoughts``) is **separate** from ``candidatesTokenCount``
      (``output``) in Gemini 2.5+. To preserve TokenAtlas's invariant that reasoning is a subset of
      output and never added twice, ``output = candidatesTokenCount + thoughtsTokenCount`` and
      ``reasoning = thoughtsTokenCount``.
    - Total stays exact: ``fresh_input + cache_read + 0 + output == promptTokenCount + candidatesTokenCount + thoughtsTokenCount``.
    """
    if not isinstance(tokens, dict):
        return None
    prompt_total = _gemini_int(tokens.get("promptTokenCount"))
    if prompt_total is None:
        prompt_total = _gemini_int(tokens.get("input"))
    cached = _gemini_int(tokens.get("cachedContentTokenCount"))
    if cached is None:
        cached = _gemini_int(tokens.get("cached"))
    candidates = _gemini_int(tokens.get("candidatesTokenCount"))
    if candidates is None:
        candidates = _gemini_int(tokens.get("output"))
    thoughts = _gemini_int(tokens.get("thoughtsTokenCount"))
    if thoughts is None:
        thoughts = _gemini_int(tokens.get("thoughts"))
    if prompt_total is None and cached is None and candidates is None and thoughts is None:
        return None
    prompt_val = 0 if prompt_total is None else prompt_total
    cached_val = 0 if cached is None else cached
    candidates_val = 0 if candidates is None else candidates
    thoughts_val = 0 if thoughts is None else thoughts
    fresh = max(0, prompt_val - cached_val)
    output = candidates_val + thoughts_val
    raw_usage = {
        "promptTokenCount": prompt_val,
        "cachedContentTokenCount": cached_val,
        "candidatesTokenCount": candidates_val,
        "thoughtsTokenCount": thoughts_val,
    }
    return raw_usage, fresh, cached_val, 0, output, thoughts_val


def collect_gemini(
    root: Path,
    start: datetime,
    end: datetime,
    paths: Iterable[Path] | None = None,
    strict: bool = False,
    diagnostics: dict | None = None,
) -> list[AttributionRecord]:
    """Collect per-message usage from standalone Gemini CLI ``session-*.json`` files."""
    diagnostics = {} if diagnostics is None else diagnostics
    for key in ("malformed_lines", "unparsed_usage_lines", "schema_errors", "stale_parser", "orphan_rows", "checks_skipped"):
        diagnostics.setdefault(key, 0)
    target_paths = list(paths) if paths is not None else gemini_sources(root)
    records: list[AttributionRecord] = []
    seen_ids: set[str] = set()
    for path in target_paths:
        if _is_antigravity_path(path):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            diagnostics["malformed_lines"] += 1
            if strict:
                continue
            continue
        if not isinstance(data, dict):
            diagnostics["malformed_lines"] += 1
            continue
        session_id = _meta_text(data.get("sessionId"), default=path.stem)
        project_hash = _meta_text(data.get("projectHash"))
        project_dir = path.parent.parent.name if path.parent.name == "chats" else path.parent.name
        project_label = project_hash or project_dir or "unknown"
        session_started = parse_iso_timestamp(data.get("startTime"))
        messages = data.get("messages")
        if not isinstance(messages, list):
            diagnostics["schema_errors"] += 1
            continue
        current_turn: str | None = None
        for idx, msg in enumerate(messages):
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "user":
                current_turn = _meta_text(msg.get("id")) or f"{session_id}:turn:{idx}"
                continue
            if mtype != "gemini":
                continue
            tokens_raw = msg.get("tokens") if isinstance(msg.get("tokens"), dict) else msg.get("usageMetadata")
            if tokens_raw is None:
                continue
            ts = parse_iso_timestamp(msg.get("timestamp")) or session_started
            if ts is None:
                diagnostics["unparsed_usage_lines"] += 1
                continue
            parsed_usage = _gemini_usage(tokens_raw)
            if parsed_usage is None:
                diagnostics["unparsed_usage_lines"] += 1
                continue
            raw_usage, fresh, cache_read, cache_write, output, reasoning = parsed_usage
            if fresh + cache_read + cache_write + output <= 0:
                continue
            raw_id = _meta_text(msg.get("id"))
            if raw_id:
                call_id, synthetic = f"{session_id}:{raw_id}", False
            else:
                call_id = "synthetic:" + _stable_hash({"session": session_id, "idx": idx, "ts": ts.isoformat(), "usage": raw_usage})
                synthetic = True
            if call_id in seen_ids:
                continue
            seen_ids.add(call_id)
            if not (start <= ts < end):
                continue
            model = _meta_text(msg.get("model"), default="unknown")
            records.append(AttributionRecord(
                harness="gemini",
                provider="google",
                timestamp=ts,
                session_id=session_id,
                call_id=call_id,
                model=model,
                effort="unknown",
                project=project_label,
                project_id=f"gemini:{project_label}",
                cwd=None,
                entrypoint="gemini-cli",
                thread_kind="main",
                agent="main",
                fresh_input=fresh,
                cache_read=cache_read,
                cache_write=cache_write,
                output=output,
                reasoning=reasoning,
                turn_id=current_turn,
                turn_confidence="observed" if current_turn else "absent",
                session_started_at=session_started,
                raw_usage=raw_usage,
                id_synthetic=synthetic,
            ))
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))


# --- Codex Cloud text-free digest schema & importer (TOKEN-267) ---------------------------------------------------------

_CODEX_CLOUD_COUNTERS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)
_CODEX_CLOUD_IDS = ("session_id", "task_id", "turn_id", "request_id", "response_id")


def codex_cloud_dedupe_key(row: dict) -> str:
    """Deterministic SHA-256 dedupe key for a normalized Codex Cloud digest row."""
    identity = [
        "codex-cloud",
        row.get("session_id") or row.get("task_id") or "",
        row.get("request_id") or row.get("response_id") or row.get("timestamp") or "",
        row.get("turn_id") or "",
        row.get("model") or "",
        *(int(row.get(k, 0)) for k in _CODEX_CLOUD_COUNTERS),
    ]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode("utf-8")).hexdigest()


def codex_cloud_digest_row(row: object) -> dict | None:
    """Reduce a Codex Cloud usage row to a strictly text-free allowlist with ``origin='codex-cloud'``."""
    if not isinstance(row, dict):
        return None
    ts_raw = row.get("timestamp")
    ts = parse_iso_timestamp(ts_raw)
    if ts is None:
        return None
    counters: dict[str, int] = {}
    for key in _CODEX_CLOUD_COUNTERS:
        val = row.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            counters[key] = val
    if not counters or sum(counters.values()) <= 0:
        return None
    out: dict = {
        "harness": "codex",
        "origin": "codex-cloud",
        "timestamp": ts_raw,
        **counters,
    }
    for key in _CODEX_CLOUD_IDS:
        val = _meta_text(row.get(key), limit=128)
        if val is not None:
            out[key] = val
    for key in ("model", "effort", "service_tier"):
        val = _meta_text(row.get(key), limit=96)
        if val is not None:
            out[key] = val
    cwd = _meta_text(row.get("cwd"), limit=256)
    if cwd is not None:
        leaf = re.sub(r"[^\w.\-]", "_", cwd.rstrip("/").rsplit("/", 1)[-1])[:64] or "unknown"
        out["cwd"] = f"cloud:{leaf}"
    out["dedupe_key"] = codex_cloud_dedupe_key(out)
    return out


def collect_codex_cloud_digest(
    source: Path | Iterable[object],
    start: datetime | None = None,
    end: datetime | None = None,
    diagnostics: dict | None = None,
) -> list[AttributionRecord]:
    """Import text-free Codex Cloud digest rows (JSONL file or iterable of dicts) as ``origin='codex-cloud'`` records."""
    diagnostics = {} if diagnostics is None else diagnostics
    for key in ("malformed_lines", "unparsed_usage_lines"):
        diagnostics.setdefault(key, 0)
    if isinstance(source, (str, Path)):
        raw_rows: list[object] = []
        path = Path(source)
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                raw_rows.append(json.loads(line))
            except ValueError:
                diagnostics["malformed_lines"] += 1
    else:
        raw_rows = list(source)

    seen: set[str] = set()
    records: list[AttributionRecord] = []
    for raw in raw_rows:
        digest = codex_cloud_digest_row(raw)
        if digest is None:
            diagnostics["unparsed_usage_lines"] += 1
            continue
        dkey = digest["dedupe_key"]
        if dkey in seen:
            continue
        seen.add(dkey)
        ts = parse_iso_timestamp(digest["timestamp"])
        if ts is None:
            continue
        if (start is not None and ts < start) or (end is not None and ts >= end):
            continue
        total_in = int(digest.get("input_tokens", 0))
        cache_read = int(digest.get("cached_input_tokens", 0))
        cache_write = int(digest.get("cache_write_input_tokens", 0))
        fresh = max(0, total_in - cache_read - cache_write)
        output = int(digest.get("output_tokens", 0))
        reasoning = int(digest.get("reasoning_output_tokens", 0))
        session_id = digest.get("session_id") or digest.get("task_id") or f"codex-cloud:{dkey[:16]}"
        call_id = digest.get("request_id") or digest.get("response_id") or f"{session_id}:{dkey[:16]}"
        cwd = digest.get("cwd")
        raw_usage = {k: int(digest.get(k, 0)) for k in _CODEX_CLOUD_COUNTERS}
        records.append(AttributionRecord(
            harness="codex",
            provider="openai",
            timestamp=ts,
            session_id=session_id,
            call_id=f"{session_id}:{call_id}",
            model=digest.get("model") or "unknown",
            effort=digest.get("effort") or "unknown",
            project=_project_name(cwd),
            project_id=cwd or "cloud:codex",
            cwd=cwd,
            entrypoint="codex-cloud",
            thread_kind="main",
            agent="main",
            fresh_input=fresh,
            cache_read=cache_read,
            cache_write=cache_write,
            output=output,
            reasoning=reasoning,
            turn_id=digest.get("turn_id"),
            turn_confidence="observed" if digest.get("turn_id") else "absent",
            raw_usage=raw_usage,
            id_synthetic=not bool(digest.get("request_id") or digest.get("response_id")),
        ))
    return sorted(records, key=lambda item: (item.timestamp, item.session_id, item.call_id))
