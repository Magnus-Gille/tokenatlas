"""Project identity (TOKEN-187): one project per git repository, not one per working directory.

A request's working directory is a poor project name: one repository shows up as its root, its subdirectories, every
worktree and every checkout on another machine. This module resolves each (machine, directory) to a project:

1. **Git facts recorded at refresh.** For a directory that exists on the machine that ran the refresh, `locate` reads
   the repository's own files (`.git`, `commondir`, `config`, `HEAD`); it never runs git and never touches the network.
   The facts (main worktree root, normalized remote, worktree name) are kept in the history's `meta` table under
   `project_roots`, per machine, so a worktree that is deleted later keeps its project and a snapshot import brings
   another machine's facts along.
2. **Same remote, one project.** Directories whose repository has the same normalized remote (`github.com/owner/repo`)
   are one project, whatever the machine or path.
3. **Path fallbacks** for directories without facts (removed before this version recorded them, or from a machine
   that runs an older version): a directory under a known repository root rolls up to it; `.../.claude/worktrees/<n>`
   and `.../worktrees/<n>` roll up to the directory that holds them; a sibling named `<repo>-<suffix>` of a known
   repository rolls up to it; a directory on another machine named exactly like a known repository joins it.
4. **Buckets** for what is left and is not a project: Cowork `outputs` folders, subagent `agent-<id>` folders, and
   scratch directories (temporary directories, the home directory, names of four characters or fewer directly in a home or scratch folder).

Every other directory stays its own project with its original id, so nothing that has no better answer changes.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

META_KEY = 'project_roots'
BUCKETS = {'cowork': 'Cowork', 'subagents': 'Subagents', 'other': 'Other', 'multi_repo': 'Multi-repo'}
BUCKET_PREFIX = 'bucket:'
GIT_PREFIX = 'git:'
REPO_PREFIX = 'repo:'
_AGENT = re.compile(r'agent-[0-9A-Za-z]{6,}')
_TEMP = re.compile(r'^(/private)?/(tmp|var/folders|var/tmp)(/|$)|^/dev/shm(/|$)|[\\/](Temp|tmp)[\\/]', re.IGNORECASE)
_SCRATCH_NAMES = frozenset('tmp temp scratch test tests sandbox playground desktop downloads documents'.split())
_WORKTREE_PARENTS = ('/.claude/worktrees/', '/.worktrees/', '/worktrees/')
_WORKTREE_CONTAINER_SUFFIXES = ('-worktrees', '_worktrees', '.worktrees', '-wt', '_wt', '.wt')
_HOME = re.compile(r'^(/Users/[^/]+|/home/[^/]+|/root|[A-Za-z]:[\\/]Users[\\/][^\\/]+)[\\/]?$')
MAX_DEPTH = 40
# Directory names that sit at a repository's root: a directory that holds a saved directory by one of these names is a repository
# even without git facts (a folder of repositories such as ~/repos is not: its children have project names).
_SOURCE_DIRS = frozenset('src src-tauri crates lib libs app apps packages pkg cmd internal web www backend frontend server client '
                         'services infra k8s scripts tests test docs examples tools bin api ui core'.split())
MAX_CONFIG = 256 * 1024
_TOOL_PATH_FIELDS = ('file_path', 'path', 'workdir')
_CD_CMD = re.compile(r'(?:^|[;&|(\n])\s*cd\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s;&|)\'"]+))')
_GIT_C_CMD = re.compile(r'(?:^|[;&|(\s])git\b(?:[^;&|\n]*?)\s-C\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s;&|)\'"]+))')


def _has_git(directory: str) -> bool:
    marker = os.path.join(directory, '.git')
    try:
        return os.path.isdir(marker) or os.path.isfile(marker)
    except (OSError, ValueError):
        return False


def child_git_repos(directory: Any) -> dict[str, str]:
    """For a multi-repo workspace parent directory, return {child_name: child_path} for immediate child git repos.

    A multi-repo workspace parent is an existing local absolute directory with no `.git` of its own and at least 2
    immediate non-symlink child directories containing `.git` (helper folders like `scripts/` or `docs/` are allowed
    when >= 2 child git repos exist). Returns {} otherwise. Never raises and never runs git.
    """
    if not isinstance(directory, str) or not directory or len(directory) > 4096 or not os.path.isabs(directory):
        return {}
    norm_dir = os.path.normpath(directory)
    try:
        if not os.path.isdir(norm_dir) or _has_git(norm_dir):
            return {}
        repos = {}
        with os.scandir(norm_dir) as entries:
            for entry in entries:
                if entry.name.startswith('.'):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if _has_git(entry.path):
                    repos[entry.name] = os.path.normpath(entry.path)
    except (OSError, ValueError):
        return {}
    return repos if len(repos) >= 2 else {}


def is_multi_repo_parent(directory: Any) -> bool:
    """True when `directory` is an existing local multi-repo workspace parent directory."""
    return bool(child_git_repos(directory))


def _command_refs(text: Any) -> list[str]:
    if not isinstance(text, str) or not text:
        return []
    refs = []
    for pattern in (_CD_CMD, _GIT_C_CMD):
        for match in pattern.finditer(text):
            target = match.group(1) or match.group(2) or match.group(3)
            if target:
                refs.append(target)
    return refs


def _extract_cmd_refs(val: Any) -> list[str]:
    if isinstance(val, str) and val:
        return _command_refs(val)
    if not isinstance(val, list):
        return []
    refs: list[str] = []
    strs = [x for x in val if isinstance(x, str)]
    has_git = bool(strs and os.path.basename(strs[0]) == 'git')
    for i, token in enumerate(strs):
        if token == '-C' and has_git and i + 1 < len(strs):
            refs.append(strs[i + 1])
        elif token in ('-c', '-lc') and i + 1 < len(strs) and i > 0 and os.path.basename(strs[i - 1]) in ('sh', 'bash', 'zsh'):
            refs.extend(_command_refs(strs[i + 1]))
    return refs


def _extract_tool_refs(tool_input: Any) -> list[str]:
    """Extract candidate path references from allowlisted tool-use input fields only."""
    if not isinstance(tool_input, dict):
        return []
    refs = []
    for field in _TOOL_PATH_FIELDS:
        val = tool_input.get(field)
        if isinstance(val, str) and val.strip():
            refs.append(val.strip())
    for cmd_field in ('command', 'cmd'):
        refs.extend(_extract_cmd_refs(tool_input.get(cmd_field)))
    return refs


def _match_child_repo(raw: str, norm_parent: str, prefix: str, repos: dict[str, str]) -> str | None:
    if not raw or len(raw) > 4096 or '$' in raw or '`' in raw:
        return None
    cand = os.path.expanduser(raw) if raw == '~' or raw.startswith('~/') else raw
    if not os.path.isabs(cand):
        cand = os.path.join(norm_parent, cand)
    norm_cand = os.path.normpath(cand)
    if not norm_cand.startswith(prefix):
        return None
    first = norm_cand[len(prefix):].split(os.sep, 1)[0]
    return repos.get(first)


def resolve_child_repo_refs(parent: Any, tool_input: Any, children: dict[str, str] | None = None) -> set[str]:
    """Return the set of existing direct child git repo paths under `parent` referenced by `tool_input`."""
    if not isinstance(parent, str) or not parent:
        return set()
    repos = child_git_repos(parent) if children is None else children
    if not repos:
        return set()
    norm_parent = os.path.normpath(parent)
    prefix = norm_parent if norm_parent.endswith(os.sep) else norm_parent + os.sep
    found = set()
    for raw in _extract_tool_refs(tool_input):
        matched = _match_child_repo(raw, norm_parent, prefix, repos)
        if matched is not None:
            found.add(matched)
    return found


def pick_child_repo(turn_refs: set[str] | None, session_refs: set[str] | None = None) -> str | None:
    """Return the single unambiguous child repo path, or None if 0 or >1 repos are touched."""
    if turn_refs:
        return next(iter(turn_refs)) if len(turn_refs) == 1 else None
    if session_refs and len(session_refs) == 1:
        return next(iter(session_refs))
    return None


def _path(text: str) -> PurePosixPath | PureWindowsPath:
    return PureWindowsPath(text) if re.match(r'^[A-Za-z]:[\\/]', text) or '\\' in text and '/' not in text else PurePosixPath(text)


def _parent(text: str) -> str:
    return str(text).replace('\\', '/').rstrip('/').rpartition('/')[0]


def _name(text: str) -> str:
    return _path(text).name or str(text)


def _split_remote_host_path(url: str) -> tuple[str, str] | None:
    if '://' in url:
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        host = (parts.hostname or '').lower()
        return None if parts.scheme == 'file' or not host else (host, parts.path)
    if re.match(r'^[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)+/[^:]+$', url):
        host, path = url.split('/', 1)
        return host.lower(), path
    match = re.match(r'^(?:[^@/]+@)?([^:/]+):(?!/)(.+)$', url)
    return (match.group(1).lower(), match.group(2)) if match else None


def normalize_remote(url: Any) -> str | None:
    """`host/owner/repo` (lower-case host, no scheme, user, port, `.git` or trailing slash), or None when it is not a remote URL."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url or len(url) > 1024:
        return None
    parsed = _split_remote_host_path(url)
    if parsed is None:
        return None
    host, path = parsed
    path = path.strip('/')
    if path.endswith('.git'):
        path = path[:-4]
    path = path.strip('/')
    if not path or not re.fullmatch(r'[0-9a-z.-]+', host) or any(part in ('', '.', '..') for part in path.split('/')):
        return None
    return f'{host}/{path}'


def _read(path: str, limit: int = MAX_CONFIG) -> str | None:
    try:
        with open(path, 'rb') as stream:
            return stream.read(limit).decode('utf-8', 'replace')
    except OSError:
        return None


def _remote(config_text: str | None) -> str | None:
    """The `origin` remote URL from a git config, else the first remote's; None when there is none."""
    if not config_text:
        return None
    section, found = None, {}
    for raw in config_text.splitlines():
        line = raw.strip()
        if not line or line[0] in '#;':
            continue
        head = re.match(r'^\[\s*remote\s+"([^"]*)"\s*\]', line)
        if line.startswith('['):
            section = head.group(1) if head else None
            continue
        if section is not None:
            key, _, value = line.partition('=')
            if key.strip().lower() == 'url' and section not in found:
                found[section] = value.strip().strip('"')
    url = found.get('origin') or next(iter(found.values()), None)
    return normalize_remote(url)


def _sibling_worktree_container(cwd: str) -> tuple[str, str, str, str] | None:
    """Return (grandparent, base_repo_name, container_dir, worktree_name) for `<parent>/<repo>-worktrees/<branch>[/...]`."""
    cur = _parent(cwd)
    for _ in range(MAX_DEPTH):
        if not cur or cur == _parent(cur):
            return None
        cname = _name(cur)
        lower = cname.lower()
        for suffix in _WORKTREE_CONTAINER_SUFFIXES:
            if lower.endswith(suffix) and len(cname) > len(suffix):
                grandparent = _parent(cur)
                rel = cwd[len(cur):].strip('/\\')
                wt_name = rel.replace('\\', '/').split('/', 1)[0] if rel else ''
                if grandparent and wt_name:
                    return grandparent, cname[:-len(suffix)], cur, wt_name
        cur = _parent(cur)
    return None


def locate(cwd: Any, home: str | None = None) -> dict[str, Any] | None:
    """Git facts for an existing local directory: {'root', 'remote', 'worktree'} or None. Reads files only (never runs git).

    `root` is the main worktree's directory, `worktree` the linked worktree's directory when `cwd` is inside one (else None).
    A repository at the home directory or the filesystem root (a dotfiles repository) is not a project and gives None."""
    if not isinstance(cwd, str) or not cwd or len(cwd) > 4096 or not os.path.isabs(cwd):
        return None
    try:
        exists = os.path.isdir(cwd)
    except (OSError, ValueError):
        return None
    if not exists:
        container = _sibling_worktree_container(cwd)
        if not container:
            return None
        grandparent, base, container_dir, wt_name = container
        sibling_repo = os.path.normpath(os.path.join(grandparent, base))
        if sibling_repo == os.path.normpath(cwd) or not os.path.isdir(sibling_repo):
            return None
        located = locate(sibling_repo, home=home)
        if not located:
            return None
        return dict(root=located['root'], remote=located['remote'], worktree=os.path.normpath(os.path.join(container_dir, wt_name)))
    home = os.path.realpath(home or os.path.expanduser('~'))
    current = os.path.normpath(cwd)
    for _ in range(MAX_DEPTH):
        marker = os.path.join(current, '.git')
        if os.path.isdir(marker):
            git_dir, top, worktree = marker, current, None
            break
        if os.path.isfile(marker):
            text = _read(marker, 4096) or ''
            match = re.match(r'^gitdir:\s*(.+?)\s*$', text.splitlines()[0] if text.splitlines() else '')
            if not match:
                return None
            git_dir = match.group(1)
            if not os.path.isabs(git_dir):
                git_dir = os.path.normpath(os.path.join(current, git_dir))
            top, worktree = current, current
            break
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    else:
        return None
    common = git_dir
    pointer = _read(os.path.join(git_dir, 'commondir'), 4096)
    if pointer and pointer.strip():
        common = os.path.normpath(os.path.join(git_dir, pointer.strip()))
    elif worktree is not None and os.path.basename(os.path.dirname(git_dir)) == 'worktrees':
        common = os.path.dirname(os.path.dirname(git_dir))
    if worktree is not None and os.path.basename(common) != '.git':
        worktree = None if os.path.normpath(common) == os.path.normpath(git_dir) else worktree  # a submodule's gitdir is not a worktree
    root = os.path.dirname(common) if os.path.basename(common) == '.git' else top
    if worktree is not None and os.path.normpath(worktree) == os.path.normpath(root):
        worktree = None
    try:
        if os.path.realpath(root) in (home, os.path.realpath(os.sep)):
            return None
    except (OSError, ValueError):
        return None
    return dict(root=root, remote=_remote(_read(os.path.join(common, 'config'))), worktree=worktree)


def load(text: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """{machine: {directory: facts}} from the meta value (malformed parts are dropped)."""
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return {}
    out = {}
    for machine, entries in (value or {}).items() if isinstance(value, dict) else ():
        if not isinstance(machine, str) or not isinstance(entries, dict):
            continue
        for cwd, facts in entries.items():
            if isinstance(cwd, str) and isinstance(facts, dict) and isinstance(facts.get('root'), str):
                remote = facts.get('remote')
                worktree = facts.get('worktree')
                out.setdefault(machine, {})[cwd] = dict(root=facts['root'], remote=normalize_remote(remote) if isinstance(remote, str) else None,
                                                        worktree=worktree if isinstance(worktree, str) else None)
    return out


def dump(roots: dict[str, Any]) -> str:
    return json.dumps(roots, sort_keys=True, separators=(',', ':'))


def merge(base: dict[str, dict[str, Any]], incoming: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Facts of `incoming` added to `base` (a machine's own facts win: a key already present is kept)."""
    out = {machine: dict(entries) for machine, entries in base.items()}
    for machine, entries in incoming.items():
        target = out.setdefault(machine, {})
        for cwd, facts in entries.items():
            target.setdefault(cwd, facts)
    return out


def _bucket(cwd: str, name: str, home: set[str], short: bool = True) -> str | None:
    lowered = cwd.replace('\\', '/').lower()
    if name == 'outputs' or '/local-agent-mode-sessions/' in lowered:
        return 'cowork'
    if _AGENT.fullmatch(name):
        return 'subagents'
    parent = str(_path(cwd).parent).rstrip('/\\')
    loose = parent in home or _HOME.match(parent) or _path(parent).name.lower() in _SCRATCH_NAMES  # directly in a home or scratch folder
    if _TEMP.search(cwd) or cwd.rstrip('/\\') in home or _HOME.match(cwd) or short and loose and len(name) <= 4 or name.lower() in _SCRATCH_NAMES:
        return 'other'
    return None


def _first(path: str, root: str) -> str:
    """The first component of `path` below `root`."""
    return path[len(root):].replace('\\', '/').strip('/').split('/', 1)[0]


def _under(path: str, root: str) -> bool:
    return path != root and path.startswith(root.rstrip('/\\') + ('\\' if '\\' in root and '/' not in root else '/'))


class Resolver:
    """Resolve (machine, directory) pairs to (project id, label, second level). Built once per history over every saved pair."""

    def __init__(self, roots: dict[str, Any] | None, pairs: Any, homes: Any = None) -> None:
        self.roots = roots or {}
        self.homes = {h.rstrip('/\\') for h in (homes or ()) if h} | {os.path.expanduser('~').rstrip('/\\')}
        self.cache = {}
        self.names = {}      # project id -> repository name
        self.root_ids = {}   # (machine, root directory) -> project id
        for machine, entries in self.roots.items():
            for facts in entries.values():
                pid = self._git_id(facts)
                self.root_ids[(machine, facts['root'])] = pid
                self.names.setdefault(pid, facts['remote'].rsplit('/', 1)[-1] if facts.get('remote') else _name(facts['root']))
        pairs = [(m, d) for m, d in pairs if isinstance(d, str) and d and d != 'unknown']
        # Directories without facts that hold other saved directories (or a worktrees folder) are repositories too.
        by_machine = {}
        for machine, cwd in pairs:
            by_machine.setdefault(machine, set()).add(cwd)
        inferred = {}
        for machine, dirs in by_machine.items():
            for cwd in dirs:
                if self.roots.get(machine, {}).get(cwd) or self._under_root(machine, cwd):
                    continue
                holder = self._holder(cwd)
                if holder and not self.roots.get(machine, {}).get(holder) and not self._under_root(machine, holder) \
                        and not _bucket(holder, _name(holder), self.homes, short=False):
                    inferred.setdefault((machine, holder), _name(holder))
            for cwd in dirs:
                if cwd in inferred or self.roots.get(machine, {}).get(cwd) or self._under_root(machine, cwd) \
                        or _bucket(cwd, _name(cwd), self.homes, short=False) or self._holder(cwd):
                    continue
                if is_multi_repo_parent(cwd):
                    continue
                if any(_under(other, cwd) and not self._holder(other) and _first(other, cwd) in _SOURCE_DIRS
                       and (machine, cwd.rstrip('/\\') + ('\\' if '\\' in cwd and '/' not in cwd else '/') + _first(other, cwd)) not in self.root_ids
                       for other in dirs):
                    inferred.setdefault((machine, cwd), _name(cwd))
        # An inferred repository named like a repository with facts joins it; inferred ones that share a name across machines are one.
        known_by_name = {}
        for pid, name in self.names.items():
            known_by_name.setdefault(name.lower(), set()).add(pid)
        first_path = {}
        for (machine, root), name in sorted(inferred.items(), key=lambda kv: (kv[0][1], str(kv[0][0]))):
            facts_ids = known_by_name.get(name.lower())
            if facts_ids and len(facts_ids) == 1:
                pid = next(iter(facts_ids))
            else:
                pid = first_path.setdefault(name.lower(), root)
                self.names.setdefault(pid, name)
            self.root_ids[(machine, root)] = pid
        self.by_name = {}
        for pid, name in self.names.items():
            self.by_name.setdefault(name.lower(), set()).add(pid)
        self.parents = {}  # (machine, directory holding a repository) -> ids of the repositories in it: where a sibling worktree may sit
        for (machine, root), pid in self.root_ids.items():
            self.parents.setdefault((machine, _parent(root)), set()).add(pid)
        for machine, cwd in pairs:
            self.resolve(machine, cwd)
        self._label()

    @staticmethod
    def _git_id(facts: dict[str, Any]) -> str:
        return GIT_PREFIX + facts['remote'] if facts.get('remote') else REPO_PREFIX + facts['root']

    @staticmethod
    def _holder(cwd: str) -> str | None:
        """(directory that holds a worktrees folder) for `.../.claude/worktrees/<n>`-like paths, else None."""
        normal = cwd.replace('\\', '/')
        for marker in _WORKTREE_PARENTS:
            at = normal.find(marker)
            if at > 0:
                return cwd[:at]
        return None

    def _under_root(self, machine: Any, cwd: str) -> tuple[str, str] | None:
        best = None
        for (m, root), pid in self.root_ids.items():
            if m == machine and _under(cwd, root) and (best is None or len(root) > len(best[0])):
                best = (root, pid)
        return best

    def _unique(self, name: str) -> str | None:
        found = self.by_name.get(name.lower())
        return next(iter(found)) if found and len(found) == 1 else None

    def _is_multi_repo(self, machine: Any, cwd: Any) -> bool:
        if not isinstance(cwd, str) or not cwd or cwd == 'unknown':
            return False
        if self.roots.get(machine, {}).get(cwd) or (machine, cwd) in self.root_ids or self._under_root(machine, cwd):
            return False
        if self._holder(cwd) or _bucket(cwd, _name(cwd), self.homes, short=False):
            return False
        norm = cwd.rstrip('/\\')
        if len(self.parents.get((machine, norm), ())) >= 2:
            return True
        return is_multi_repo_parent(cwd)

    def _find_sibling_worktree(self, machine: Any, cwd: str, name: str) -> tuple[str, str] | None:
        parent_ids = self.parents.get((machine, _parent(cwd)), ())
        for at in range(len(name) - 1, 0, -1):
            if name[at] in '-_.':
                candidate = self._unique(name[:at])
                if candidate and candidate in parent_ids:
                    return candidate, name
        container = _sibling_worktree_container(cwd)
        if container:
            grandparent, base, _container_dir, wt_name = container
            sep = '\\' if '\\' in grandparent and '/' not in grandparent else '/'
            sibling_root = grandparent.rstrip('/\\') + sep + base
            pid = self.root_ids.get((machine, sibling_root))
            if pid:
                return pid, wt_name
            in_parent = self.by_name.get(base.lower(), set()) & self.parents.get((machine, grandparent), set())
            if len(in_parent) == 1:
                return next(iter(in_parent)), wt_name
        return None

    def _find(self, machine: Any, cwd: str) -> tuple[str, str | None] | None:
        """(project id, second level) or None for a directory without a better answer."""
        facts = self.roots.get(machine, {}).get(cwd)
        if facts:
            pid = self._git_id(facts)
            if facts.get('worktree'):
                return pid, _name(facts['worktree'])
            return pid, (cwd[len(facts['root']):].strip('/\\') or None) if _under(cwd, facts['root']) else None
        if (machine, cwd) in self.root_ids:
            return self.root_ids[(machine, cwd)], None
        holder = self._holder(cwd)
        if holder:
            tail = cwd.replace('\\', '/')[len(holder):].strip('/').split('/')
            second = tail[-1] if tail[-1] and len(tail) >= 2 and tail[-2] in ('worktrees',) else '/'.join(tail[2:3]) or None
            found = self._find(machine, holder)
            return (found[0] if found else holder), second
        best = self._under_root(machine, cwd)
        if best:
            return best[1], cwd[len(best[0]):].strip('/\\')
        if self._is_multi_repo(machine, cwd):
            return None
        name = _name(cwd)
        same = self._unique(name)
        return (same, None) if same else self._find_sibling_worktree(machine, cwd, name)

    def resolve(self, machine: Any, cwd: Any) -> tuple[str | None, str | None, str | None]:
        key = (machine, cwd)
        if key in self.cache:
            return self.cache[key]
        if not isinstance(cwd, str) or not cwd or cwd == 'unknown':
            result = (cwd if cwd else None, None, None)
        else:
            found = self._find(machine, cwd)
            if found:
                pid, second = found
                result = (pid, self.names.get(pid) or _name(pid), second)
            elif self._is_multi_repo(machine, cwd):
                result = (BUCKET_PREFIX + 'multi_repo', BUCKETS['multi_repo'], _name(cwd))
            else:
                bucket = _bucket(cwd, _name(cwd), self.homes)
                result = (BUCKET_PREFIX + bucket, BUCKETS[bucket], _name(cwd)) if bucket else (cwd, _name(cwd), None)
        self.cache[key] = result
        return result

    def _label(self) -> None:
        """The repository name, made unique with its owner (git remote) or a number when two projects share it."""
        used = {}
        for pid, label, _ in self.cache.values():
            if pid is not None and label is not None:
                used.setdefault(label, set()).add(pid)
        self.labels = {}
        for label, ids in used.items():
            if len(ids) == 1:
                self.labels[next(iter(ids))] = label
                continue
            for n, pid in enumerate(sorted(ids), 1):
                parts = pid[len(GIT_PREFIX):].split('/') if pid.startswith(GIT_PREFIX) else []
                self.labels[pid] = f'{parts[-2]}/{parts[-1]}' if len(parts) >= 3 else f'{label} · {n}'

    def label(self, pid: str | None, fallback: str | None = None) -> str | None:
        return self.labels.get(pid, fallback)


def _apply_project_aliases(resolved: dict[Any, tuple[Any, Any, Any]], project_aliases: dict[str, str]) -> None:
    known_targets: dict[str, tuple[str, Any]] = {}
    for (_, raw), (pid, label, _) in resolved.items():
        if pid is None:
            continue
        known_targets.setdefault(pid, (pid, label))
        if isinstance(raw, str):
            known_targets.setdefault(raw, (pid, label))
        if isinstance(label, str):
            known_targets.setdefault(label, (pid, label))

    def _follow(key: str) -> str:
        cur, seen = key, {key}
        while cur in project_aliases and project_aliases[cur] not in seen:
            cur = project_aliases[cur]
            seen.add(cur)
        return cur

    for pair, (pid, label, second) in list(resolved.items()):
        target = next((_follow(c) for c in (pair[1], pid, label) if isinstance(c, str) and c in project_aliases), None)
        if target is None:
            continue
        if target in known_targets:
            t_pid, t_label = known_targets[target]
        else:
            t_pid, t_label = target, (_name(target) if ('/' in target or '\\' in target) else target)
        resolved[pair] = (t_pid, t_label, second)


def apply(records: list[dict[str, Any]], roots: dict[str, Any] | None, homes: Any = None, project_aliases: dict[str, str] | None = None) -> Resolver:
    """Resolve every record's project in place: `project_id` and `project_label` become the project's, `project_path` keeps the
    directory id it was saved with and `project_sub` names the worktree, subdirectory or bucket member (None at a project's root).
    Returns the Resolver (its `aliases` map a directory or label to the project id, for --project)."""
    pairs = {(r.get('machine'), r.get('project_id')) for r in records}
    resolver = Resolver(roots, sorted(pairs, key=lambda p: (str(p[0]), str(p[1]))), homes)
    resolved = {pair: (pid, resolver.label(pid, label), second)
                for pair in pairs for pid, label, second in (resolver.resolve(*pair),)}
    if project_aliases:
        _apply_project_aliases(resolved, project_aliases)
    for r in records:
        if 'project_path' in r:
            continue
        raw = r.get('project_id')
        pid, label, second = resolved[(r.get('machine'), raw)]
        r['project_path'] = raw
        r['project_id'] = pid
        if label is not None:
            r['project_label'] = label
        r['project_sub'] = second
    aliases = {}
    for (_, raw), (pid, label, _) in resolved.items():
        if pid is None:
            continue
        aliases.setdefault(pid, pid)
        if isinstance(raw, str):
            aliases.setdefault(raw, pid)
        if isinstance(label, str):
            aliases.setdefault(label, pid)
    resolver.aliases = aliases
    return resolver


def canonical(wanted: str | None, resolver: Resolver | None) -> str | None:
    """The project id a --project value names (a project id, a saved directory or a project label); the value itself when unknown."""
    if wanted is None or resolver is None:
        return wanted
    return getattr(resolver, 'aliases', {}).get(wanted, wanted)


def _accum_summary_record(groups: dict[Any, dict[str, Any]], r: dict[str, Any], cost_of: Any) -> None:
    pid = r.get('project_id')
    g = groups.get(pid)
    if g is None:
        g = groups[pid] = dict(project=pid, label=r.get('project_label'), directories=set(), requests=0, tokens=0, cost=0.0, priced=0, second={})
    g['requests'] += 1
    g['tokens'] += sum(v or 0 for k, v in (r.get('tokens') or {}).items() if k != 'reasoning')
    if r.get('project_path', pid) is not None:
        g['directories'].add(r.get('project_path', pid))
    cost = cost_of(r)
    if cost is not None:
        g['cost'] += cost
        g['priced'] += 1
    sub = r.get('project_sub')
    if sub:
        g['second'][sub] = g['second'].get(sub, 0) + 1


def summary(records: list[dict[str, Any]], cost_of: Any, limit: int | None = None, redact: bool = False) -> list[dict[str, Any]]:
    """Projects by list-price cost: [{project, label, directories, requests, tokens, cost, cost_complete, second_level}], costliest first.
    `directories` lists the saved directories that rolled up into the project; `second_level` the worktrees, subdirectories or bucket
    members with their request counts (largest first, at most 10). With `redact` the project is a pseudonym (Project 001 in cost order)
    and no name or path is kept: only counts."""
    groups: dict[Any, dict[str, Any]] = {}
    for r in records:
        _accum_summary_record(groups, r, cost_of)
    out = [
        dict(project=g['project'], label=g['label'], directories=sorted(g['directories']), requests=g['requests'], tokens=g['tokens'],
             cost=g['cost'] if g['priced'] else None, cost_complete=g['priced'] == g['requests'],
             second_level=[dict(name=k, requests=v) for k, v in sorted(g['second'].items(), key=lambda kv: (-kv[1], kv[0]))[:10]])
        for g in groups.values()
    ]
    out.sort(key=lambda p: (p['cost'] is None, -(p['cost'] or 0), -p['tokens'], str(p['project'])))
    for i, p in enumerate(out, 1):
        p['directory_count'] = len(p['directories'])
        if redact:
            p.update(project=f'Project {i:03d}', label=f'Project {i:03d}', directories=[],
                     second_level=[dict(name=None, requests=s['requests']) for s in p['second_level']])
    return out[:limit] if limit else out
