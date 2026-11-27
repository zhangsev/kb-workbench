"""Code retrieval: routing over configured repos, CodeGraph queries, ripgrep exact
fallback, cross-service expansion, RRF fusion, provenance and index freshness."""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import subprocess
import threading
import time
from concurrent.futures import Future, wait as wait_futures
from pathlib import Path

from .config import Config, Repo
from .downstream import ManagedSession
from .store import Store
from .util import (
    cjk_pieces,
    extract_terms,
    find_rg,
    git_state,
    kill_proc,
    log,
    rrf,
    run_proc,
    sha,
)

CROSS_HINTS = (
    "跨服务", "跨仓", "上下游", "上游", "下游", "调用链", "链路", "调用方", "谁调用",
    "哪些服务", "哪些仓库", "归属", "消费", "订阅", "发布",
    "cross-service", "upstream", "downstream", "caller",
)
_SECTION = re.compile(r"^\*\*`(.+?)`\*\*(?: — (.*))?$")
_NUMBERED = re.compile(r"^(\d+)\t")
GIT_MEMO_SECONDS = 2.0
MAX_EXACT_REPOS = 8
CONTEXT_LINES = 3
_HAS_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
# type declarations and method/function signatures in Java-like and scripting languages
_DECL = re.compile(
    r"^\s*(?:(?:public|protected|private|abstract|static|final|sealed|default|synchronized|export|async)\s+)*"
    r"(?:(?:class|interface|enum|record|@interface)\s+\w+"
    r"|(?:def|func|function|fn)\s+\w+"
    r"|(?:public|protected|private)\s[^=;]*\([^;]*\)\s*(?:throws\s+[\w.,\s]+)?\{?\s*$)")
RG_GLOBS = ["!.git", "!.codegraph*", "!target", "!build", "!node_modules", "!*.class", "!*.jar"]
_SKIP_DIRS = {".git", "target", "build", "node_modules", "__pycache__"}


def _public(routing: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in routing]


def _wall_ms(spans: list[tuple[float, float]]) -> float:
    """Merged wall-clock duration in ms across possibly overlapping worker intervals."""
    if not spans:
        return 0.0
    merged: list[tuple[float, float]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return round(sum(e - s for s, e in merged) * 1000, 1)


def _cum_ms(spans: list[tuple[float, float]]) -> float:
    return round(sum(e - s for s, e in spans) * 1000, 1)


def _fs_digest(root: Path, max_files: int = 100_000) -> str | None:
    """Fast directory stat digest when git is unavailable, so exact cache still hits
    on unchanged repos and invalidates on the next request when files change."""
    root_str = str(root)
    prefix_len = len(root_str) + (0 if root_str.endswith(("/", "\\")) else 1)
    entries = []
    stack = [root_str]
    seen = 0
    try:
        while stack:
            cur = stack.pop()
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if name in _SKIP_DIRS or name.startswith(".codegraph"):
                            continue
                        stack.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        if name.endswith((".class", ".jar")):
                            continue
                        seen += 1
                        if seen > max_files:
                            return None
                        st = entry.stat(follow_symlinks=False)
                        rel = entry.path[prefix_len:].replace("\\", "/")
                        entries.append((rel, st.st_mtime_ns, st.st_size))
    except OSError:
        return None
    entries.sort()
    return sha(entries)


class _BoundedPool:
    """Daemon-thread worker pool whose shutdown never blocks on stuck tasks."""

    def __init__(self, max_workers: int):
        self._workers = max(1, max_workers)
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._closed = False
        for i in range(self._workers):
            t = threading.Thread(target=self._worker, name=f"kbw-code-{i}", daemon=True)
            t.start()

    def _worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            fut, fn, args, kwargs = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as exc:
                fut.set_exception(exc)

    def submit(self, fn, *args, **kwargs) -> Future:
        fut: Future = Future()
        if self._closed:
            fut.cancel()
            return fut
        self._q.put((fut, fn, args, kwargs))
        return fut

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _ in range(self._workers):
            self._q.put(None)


class _SearchContext:
    """Per-query state: intra-query caches, time budget, active subprocesses and metrics."""

    def __init__(self, budget_s: float | None):
        self.t0 = time.perf_counter()
        self.budget_s = budget_s if (budget_s is not None and budget_s > 0) else None
        self.deadline = (time.monotonic() + self.budget_s) if self.budget_s is not None else None
        self.lock = threading.Lock()

        # Intra-query caches (reused even when git is absent; discarded after this query)
        self.files: dict[str, list[str]] = {}
        self.git: dict[str, dict] = {}
        self.rg_exact_cache: dict[tuple, list[dict]] = {}
        # Per-(repo, context): {"searched": set[str], "hits": dict[(path,line), dict], "lines": dict[path, dict[int,str]]}
        self.rg_repo_terms: dict[tuple[str, int], dict] = {}

        self.active_procs: set[subprocess.Popen] = set()
        self.completed_routing: dict[str, dict] = {}
        self.budget_exhausted = False
        self.candidate_repos = 0
        self.scanned_repos: list[str] = []
        self.timed_out_repos: set[str] = set()

        # Timings & call counts
        self.coverage_ms = 0.0
        self.route_ms = 0.0
        self.cjk_retry_ms = 0.0
        self.cjk_retry_calls = 0
        self.codegraph_ms = 0.0
        self.codegraph_calls = 0
        self.assemble_ms = 0.0
        self.assemble_calls = 0

        self.rg_spans: list[tuple[float, float]] = []
        self.rg_calls = 0
        self.rg_utf8_calls = 0
        self.rg_gb18030_calls = 0
        self.rg_cache_hits = 0

        self.rg_files_spans: list[tuple[float, float]] = []
        self.rg_files_calls = 0
        self.rg_files_cache_hits = 0

        self.timeouts = 0
        self.route_expansions = 0
        self.codegraph_expansions = 0

    def remaining(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def expired(self) -> bool:
        if self.deadline is None:
            return False
        if time.monotonic() >= self.deadline:
            with self.lock:
                self.budget_exhausted = True
            return True
        return False

    def register_proc(self, proc: subprocess.Popen) -> None:
        with self.lock:
            self.active_procs.add(proc)

    def unregister_proc(self, proc: subprocess.Popen) -> None:
        with self.lock:
            self.active_procs.discard(proc)

    def cancel_active(self) -> None:
        with self.lock:
            procs = list(self.active_procs)
        for proc in procs:
            kill_proc(proc)

    def note_scanned(self, repo_name: str) -> None:
        with self.lock:
            if repo_name not in self.scanned_repos:
                self.scanned_repos.append(repo_name)

    def note_timeout(self, repo_name: str | None = None, *, budget: bool = False) -> None:
        with self.lock:
            self.timeouts += 1
            if repo_name:
                self.timed_out_repos.add(repo_name)
            if budget or (self.deadline is not None and time.monotonic() >= self.deadline):
                self.budget_exhausted = True

    @property
    def partial(self) -> bool:
        return bool(self.budget_exhausted or self.timed_out_repos)

    def timings_dict(self) -> dict:
        with self.lock:
            rg_spans = list(self.rg_spans)
            rg_files_spans = list(self.rg_files_spans)
            expansions = self.route_expansions + self.codegraph_expansions
            return {
                "total_ms": round((time.perf_counter() - self.t0) * 1000, 1),
                "route_ms": round(self.route_ms, 1),
                "rg_ms": _wall_ms(rg_spans),
                "rg_cum_ms": _cum_ms(rg_spans),
                "rg_calls": self.rg_calls,
                "rg_utf8_calls": self.rg_utf8_calls,
                "rg_gb18030_calls": self.rg_gb18030_calls,
                "rg_cache_hits": self.rg_cache_hits,
                "rg_files_ms": _wall_ms(rg_files_spans),
                "rg_files_cum_ms": _cum_ms(rg_files_spans),
                "rg_files_calls": self.rg_files_calls,
                "rg_files_cache_hits": self.rg_files_cache_hits,
                "cjk_retry_ms": round(self.cjk_retry_ms, 1),
                "cjk_retry_calls": self.cjk_retry_calls,
                "codegraph_ms": round(self.codegraph_ms, 1),
                "codegraph_calls": self.codegraph_calls,
                "assemble_ms": round(self.assemble_ms, 1),
                "assemble_calls": self.assemble_calls,
                "coverage_ms": round(self.coverage_ms, 1),
                "candidate_repos": self.candidate_repos,
                "scanned_repos": len(self.scanned_repos),
                "timeouts": self.timeouts,
                "expansions": expansions,
                "route_expansions": self.route_expansions,
                "codegraph_expansions": self.codegraph_expansions,
            }


def parse_explore(text: str) -> list[dict]:
    """Split codegraph_explore output into per-file sections.

    Upstream format (codegraph 1.6.2, src/mcp/tools.ts): each file section starts
    with a line "**`<path>`** — <symbols>", and source lines are "<n>\\t<code>".
    """
    sections, cur = [], None
    for line in text.splitlines():
        m = _SECTION.match(line)
        if m:
            cur = {"path": m.group(1), "symbols": m.group(2) or "", "body": [], "start": None, "end": None}
            sections.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("**"):  # trailing pointer list or another bold label
            cur = None
            continue
        n = _NUMBERED.match(line)
        if n:
            num = int(n.group(1))
            cur["start"] = num if cur["start"] is None else cur["start"]
            cur["end"] = num
        cur["body"].append(line)
    return sections


class Code:
    def __init__(self, cfg: Config, store: Store, codegraph: ManagedSession):
        self.cfg, self.store, self.codegraph = cfg, store, codegraph
        self._rg = find_rg()
        self._files: dict[str, tuple] = {}
        self._git_memo: dict[str, tuple] = {}
        self._state_lock = threading.Lock()

    # ------------------------------------------------------------ state

    def _git(self, repo: Repo, fresh: bool = False, ctx: _SearchContext | None = None) -> dict:
        """git state, remembered per query and briefly across calls."""
        if not fresh and ctx is not None:
            with ctx.lock:
                if repo.name in ctx.git:
                    return ctx.git[repo.name]
        now = time.monotonic()
        with self._state_lock:
            memo = self._git_memo.get(repo.name)
        if not fresh and memo and now - memo[0] < GIT_MEMO_SECONDS:
            if ctx is not None:
                with ctx.lock:
                    ctx.git[repo.name] = memo[1]
            return memo[1]
        state = git_state(repo.path) if repo.path.is_dir() else {"head": None, "dirty": None, "dirty_digest": None}
        with self._state_lock:
            self._git_memo[repo.name] = (now, state)
        if ctx is not None:
            with ctx.lock:
                ctx.git[repo.name] = state
        return state

    def repo_state(self, repo: Repo, fresh: bool = False, ctx: _SearchContext | None = None) -> dict:
        exists = repo.path.is_dir()
        indexed = exists and any(repo.path.glob(".codegraph*/codegraph.db"))
        state = self._git(repo, fresh, ctx=ctx)
        rec = self.store.repo_index(repo.name) or {}
        if not exists:
            fresh_label = "repo_path_missing"
        elif not indexed:
            fresh_label = "not_indexed"
        elif not state["head"] or not rec.get("indexed_commit"):
            fresh_label = "unknown"
        elif rec["indexed_commit"] != state["head"]:
            fresh_label = "stale_head_moved"
        elif state["dirty"]:
            fresh_label = "uncommitted_changes"
        else:
            fresh_label = "fresh"
        return {"repo": repo.name, "path": str(repo.path), "exists": exists, "indexed": bool(indexed),
                "commit": state["head"], "dirty": state["dirty"], "dirty_digest": state["dirty_digest"],
                "indexed_commit": rec.get("indexed_commit"), "indexed_at": rec.get("indexed_at"),
                "freshness": fresh_label,
                "freshness_note": "kbw compares the commit recorded at `kbw index` with HEAD; "
                                  "CodeGraph's own watcher may already have synced newer changes"}

    def version(self, repos: list[Repo] | None = None) -> dict:
        repos = repos if repos is not None else self.cfg.repos
        if not repos:
            return {}
        pool = _BoundedPool(min(8, len(repos)))
        try:
            futs = [pool.submit(self._repo_version_entry, r) for r in repos]
            entries = [f.result() for f in futs]
        finally:
            pool.close()
        return {r.name: ent for r, ent in zip(repos, entries)}

    def _repo_version_entry(self, repo: Repo) -> list:
        s = self.repo_state(repo, True)
        digest = s["dirty_digest"]
        if s["exists"] and s["commit"] is None and digest is None:
            # No git executable or not a git checkout: hash file metadata so exact
            # cache still hits when unchanged and invalidates when any file changes.
            digest = _fs_digest(repo.path)
            if digest is None:
                digest = f"uncached:{time.monotonic_ns()}"
        return [s["commit"], digest, s["indexed"], s["indexed_commit"]]

    def coverage(self) -> dict:
        """How many configured repos have a CodeGraph index (a directory check, no git)."""
        missing = [r.name for r in self.cfg.repos
                   if not (r.path.is_dir() and any(r.path.glob(".codegraph*/codegraph.db")))]
        return {"configured": len(self.cfg.repos), "indexed": len(self.cfg.repos) - len(missing),
                "not_indexed": missing}

    # ------------------------------------------------------------ ripgrep

    @staticmethod
    def _format_hits(raw_hits: list[dict], lines: dict[str, dict[int, str]], limit: int, context: int) -> list[dict]:
        out = []
        for h in raw_hits[:limit]:
            item = dict(h)
            if context:
                near = lines.get(item["path"], {})
                span = [n for n in range(item["line"] - context, item["line"] + context + 1) if n in near]
                if span:
                    item["span"] = [span[0], span[-1]]
                    item["context"] = "\n".join(f"{n}\t{near[n]}" for n in span)
                else:
                    item["span"] = [item["line"], item["line"]]
                    item["context"] = f"{item['line']}\t{item['text']}"
            out.append(item)
        return out

    def rg(self, repo: Repo, patterns: list[str], limit: int = 40, context: int = 0,
           ctx: _SearchContext | None = None) -> list[dict] | None:
        """Exact, case-insensitive fixed-string search of file contents (code,
        comments, SQL, XML, YAML alike). None means ripgrep is not installed.
        With `context`, each hit carries the surrounding lines.

        Chinese terms get a second pass, because two common layouts hide them
        from a plain UTF-8 search: files saved as GBK/GB18030, and .properties
        files that store Chinese as \\uXXXX escapes."""
        if not self._rg or not patterns or not repo.path.is_dir():
            return None if not self._rg else []

        exact_key = (repo.name, tuple(patterns), limit, context)
        if ctx is not None:
            with ctx.lock:
                cached_exact = ctx.rg_exact_cache.get(exact_key)
                if cached_exact is not None:
                    ctx.rg_cache_hits += 1
                    return list(cached_exact)
            if ctx.expired():
                ctx.note_timeout(repo.name, budget=True)
                return []

        # Reuse per-term content scans on the same (repo, context) when Chinese retry
        # replaces a missed phrase with pieces while keeping already-scanned symbols/words.
        to_scan = list(patterns)
        prior_hits: dict[tuple[str, int], dict] = {}
        prior_lines: dict[str, dict[int, str]] = {}
        repo_term_key = (repo.name, context)
        if ctx is not None:
            with ctx.lock:
                state = ctx.rg_repo_terms.get(repo_term_key)
                if state is not None:
                    searched = state["searched"]
                    to_scan = [p for p in patterns if p not in searched]
                    wanted = set(patterns) & searched
                    if wanted:
                        for loc, h in state["hits"].items():
                            m = [p for p in h["matched"] if p in wanted]
                            if m:
                                cp = dict(h)
                                cp["matched"] = m
                                prior_hits[loc] = cp
                        for path_k, lmap in state["lines"].items():
                            prior_lines[path_k] = dict(lmap)
                    if not to_scan:
                        ctx.rg_cache_hits += 1
                        merged_cached = self._format_hits(list(prior_hits.values()), prior_lines, limit, context)
                        ctx.rg_exact_cache[exact_key] = merged_cached
                        return list(merged_cached)

        if ctx is not None:
            ctx.note_scanned(repo.name)

        had_timeout = False
        folded = [(p, p.casefold()) for p in to_scan]
        pass1 = self._rg_pass(repo, ["-F"], to_scan, context,
                              lambda low: [p for p, f in folded if f in low], ctx=ctx)
        if len(pass1) == 3:
            hits, lines, to1 = pass1
        else:
            hits, lines = pass1
            to1 = False
        had_timeout = had_timeout or to1

        cjk = [p for p in to_scan if _HAS_CJK.search(p)]
        if cjk:
            if ctx is not None and ctx.expired():
                ctx.note_timeout(repo.name, budget=True)
                had_timeout = True
            else:
                escaped = {p: "".join(f"\\u{ord(c):04x}" if ord(c) > 127 else c for c in p).casefold() for p in cjk}
                regexes = [re.escape(p) for p in cjk] + [re.escape(e) for e in escaped.values()]
                pass2 = self._rg_pass(
                    repo, ["-E", "gb18030"], regexes, context,
                    lambda low: [p for p in cjk if p.casefold() in low or escaped[p] in low], ctx=ctx)
                if len(pass2) == 3:
                    more, more_lines, to2 = pass2
                else:
                    more, more_lines = pass2
                    to2 = False
                had_timeout = had_timeout or to2
                seen = {(h["path"], h["line"]) for h in hits}
                for h in more:
                    if (h["path"], h["line"]) not in seen:
                        h["decoded_as"] = "gb18030_or_escaped"
                        hits.append(h)
                        lines.setdefault(h["path"], {}).update(more_lines.get(h["path"], {}))

        # Merge newly scanned hits with any prior cached hits from earlier passes in this query
        combined_map: dict[tuple[str, int], dict] = dict(prior_hits)
        combined_lines: dict[str, dict[int, str]] = {k: dict(v) for k, v in prior_lines.items()}
        for k, v in lines.items():
            combined_lines.setdefault(k, {}).update(v)
        for h in hits:
            loc = (h["path"], h["line"])
            if loc in combined_map:
                prev = combined_map[loc]
                prev["matched"] = list(dict.fromkeys(prev["matched"] + h["matched"]))
            else:
                combined_map[loc] = dict(h)

        formatted = self._format_hits(list(combined_map.values()), combined_lines, limit, context)

        # Partial/timed-out scans must NEVER be cached as complete results
        if ctx is not None and not had_timeout and not ctx.partial:
            with ctx.lock:
                ctx.rg_exact_cache[exact_key] = list(formatted)
                st = ctx.rg_repo_terms.setdefault(
                    repo_term_key, {"searched": set(), "hits": {}, "lines": {}}
                )
                st["searched"].update(to_scan)
                for path_k, lmap in lines.items():
                    st["lines"].setdefault(path_k, {}).update(lmap)
                for h in hits:
                    loc = (h["path"], h["line"])
                    if loc in st["hits"]:
                        st["hits"][loc]["matched"] = list(
                            dict.fromkeys(st["hits"][loc]["matched"] + h["matched"])
                        )
                    else:
                        st["hits"][loc] = dict(h)
        return formatted

    def _rg_pass(self, repo: Repo, mode: list[str], patterns: list[str], context: int, matcher,
                 ctx: _SearchContext | None = None):
        cmd = [self._rg[0], *self._rg[1], "--json", "-i", "-n", "--max-count", "5", "--max-filesize", "2M", *mode]
        if context:
            cmd += ["-C", str(context)]
        for g in RG_GLOBS:
            cmd += ["-g", g]
        for p in patterns:
            cmd += ["-e", p]
        cmd.append(str(repo.path))

        timeout = 20.0
        if ctx is not None:
            rem = ctx.remaining()
            if rem is not None:
                if rem <= 0:
                    ctx.note_timeout(repo.name, budget=True)
                    return ([], {}, True) if ctx is not None else ([], {})
                timeout = min(timeout, rem)

        is_gb = "gb18030" in mode
        t_start = time.perf_counter()
        if ctx is not None:
            with ctx.lock:
                ctx.rg_calls += 1
                if is_gb:
                    ctx.rg_gb18030_calls += 1
                else:
                    ctx.rg_utf8_calls += 1
        timed_out = False
        try:
            proc = run_proc(
                cmd, timeout=timeout,
                register=ctx.register_proc if ctx is not None else None,
                unregister=ctx.unregister_proc if ctx is not None else None,
            )
        except subprocess.TimeoutExpired:
            timed_out = True
            if ctx is not None:
                ctx.note_timeout(repo.name)
            return ([], {}, True) if ctx is not None else ([], {})
        except FileNotFoundError:
            return ([], {}, False) if ctx is not None else ([], {})
        finally:
            t_end = time.perf_counter()
            if ctx is not None:
                with ctx.lock:
                    ctx.rg_spans.append((t_start, t_end))

        root = repo.path.resolve()
        hits, lines = [], {}
        for line in proc.stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") not in ("match", "context"):
                continue
            d = ev["data"]
            path = d["path"].get("text")
            if not path:
                continue
            try:
                rel = Path(path).resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            text = (d["lines"].get("text") or "").rstrip("\r\n")
            lines.setdefault(rel, {})[d["line_number"]] = text[:300]
            if ev["type"] == "match":
                matched = matcher(text.casefold())
                if matched:
                    hits.append({"path": rel, "line": d["line_number"], "text": text[:300], "matched": matched})
        return (hits, lines, timed_out) if ctx is not None else (hits, lines)

    def outline(self, repo: Repo, rel: str, limit: int = 60) -> str:
        """Declaration lines of a file (types and method signatures) with line
        numbers: enough to see what a class offers without reading it whole."""
        path = repo.path / rel
        try:
            if path.stat().st_size > 400_000:
                return ""
            raw = path.read_bytes()
        except OSError:
            return ""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
        out = [f"{n}\t{line.rstrip()[:200]}" for n, line in enumerate(text.splitlines(), 1) if _DECL.match(line)]
        return "\n".join(out[:limit])

    def files(self, repo: Repo, ctx: _SearchContext | None = None) -> list[str]:
        """Relative paths of searchable files. Reused across a single query even when
        git is absent, and cached across queries only when git state is known."""
        if not self._rg or not repo.path.is_dir():
            return []
        if ctx is not None:
            with ctx.lock:
                if repo.name in ctx.files:
                    ctx.rg_files_cache_hits += 1
                    return ctx.files[repo.name]
        st = self._git(repo, ctx=ctx)
        key = (st["head"], st["dirty_digest"])
        with self._state_lock:
            cached = self._files.get(repo.name)
        if cached and cached[0] == key and key != (None, None):
            if ctx is not None:
                with ctx.lock:
                    ctx.files[repo.name] = cached[1]
                    ctx.rg_files_cache_hits += 1
            return cached[1]

        timeout = 30.0
        if ctx is not None:
            rem = ctx.remaining()
            if rem is not None:
                if rem <= 0:
                    ctx.note_timeout(repo.name, budget=True)
                    return []
                timeout = min(timeout, rem)
            ctx.note_scanned(repo.name)

        cmd = [self._rg[0], *self._rg[1], "--files"]
        for g in RG_GLOBS:
            cmd += ["-g", g]

        t_start = time.perf_counter()
        if ctx is not None:
            with ctx.lock:
                ctx.rg_files_calls += 1
        try:
            # run inside the repo so the output is already relative
            out = run_proc(
                cmd, cwd=repo.path, timeout=timeout,
                register=ctx.register_proc if ctx is not None else None,
                unregister=ctx.unregister_proc if ctx is not None else None,
            ).stdout
        except subprocess.TimeoutExpired:
            if ctx is not None:
                ctx.note_timeout(repo.name)
            return []
        except FileNotFoundError:
            return []
        finally:
            t_end = time.perf_counter()
            if ctx is not None:
                with ctx.lock:
                    ctx.rg_files_spans.append((t_start, t_end))

        paths = [p.replace("\\", "/") for p in out.splitlines() if p]
        if ctx is not None:
            with ctx.lock:
                ctx.files[repo.name] = paths
        if key != (None, None):
            with self._state_lock:
                self._files[repo.name] = (key, paths)
        return paths

    def path_hits(self, repo: Repo, patterns: list[str], limit: int = 40,
                  ctx: _SearchContext | None = None) -> list[dict]:
        """Files whose path or name contains a queried string (contents are not read)."""
        if not patterns:
            return []
        folded = [(p, p.casefold()) for p in patterns if "/" not in p.strip("/")]
        if not folded:
            return []
        out = []
        for rel in self.files(repo, ctx=ctx):
            low = rel.casefold()
            matched = [p for p, f in folded if f in low]
            if matched:
                name = low.rsplit("/", 1)[-1]
                out.append({"path": rel, "matched": matched, "in_name": sum(f in name for _, f in folded)})
        out.sort(key=lambda h: (-h["in_name"], -len(h["matched"]), len(h["path"])))
        return out[:limit]

    # ------------------------------------------------------------ routing

    @staticmethod
    def _meta_score(repo: Repo, ql: str) -> tuple[float, list[str]]:
        score, why = 0.0, []
        if repo.name.lower() in ql:
            score += 3; why.append("repo name")
        for pre in repo.package_prefixes:
            if pre.lower() in ql:
                score += 3; why.append(f"package prefix {pre}")
        for kw in repo.keywords:
            if kw.lower() in ql:
                score += 2; why.append(f"keyword {kw}")
        for topic in repo.topics:
            if topic.lower() in ql:
                score += 2; why.append(f"topic {topic}")
        return score, why

    def _score_repo(self, repo: Repo, ql: str, terms: list[dict],
                    ctx: _SearchContext | None = None) -> dict:
        meta_s, why = self._meta_score(repo, ql)
        score = meta_s
        texts = [t["text"] for t in terms]
        weight = {t["text"]: 1 if t["kind"] == "cjk_piece" else 2 for t in terms}
        hits = self.rg(repo, texts, 200, CONTEXT_LINES, ctx=ctx) if texts else []
        found = sorted({m for h in hits or [] for m in h["matched"]})
        if found:
            score += sum(weight[m] for m in found)
            why.append(f"found in content: {', '.join(found)}")
        p_hits = self.path_hits(repo, texts, ctx=ctx) if texts else []
        named = sorted({m for h in p_hits for m in h["matched"]})
        if named:
            score += sum(weight[m] for m in named)
            why.append(f"found in file names: {', '.join(named)}")
        entry = {
            "repo": repo.name,
            "score": score,
            "why": why,
            "terms_found": sorted(set(found) | set(named)),
            "_hits": hits if hits is not None else [],
            "_path_hits": p_hits,
            "_meta_score": meta_s,
            "_scanned": True,
        }
        if ctx is not None:
            with ctx.lock:
                ctx.completed_routing[repo.name] = entry
        return entry

    def _unscanned_entry(self, repo: Repo, ql: str) -> dict:
        meta_s, why = self._meta_score(repo, ql)
        return {
            "repo": repo.name,
            "score": meta_s,
            "why": why,
            "terms_found": [],
            "_hits": None,
            "_path_hits": None,
            "_meta_score": meta_s,
            "_scanned": False,
        }

    def _scan_batch(self, batch: list[Repo], ql: str, terms: list[dict],
                    ctx: _SearchContext | None = None) -> list[dict]:
        """Scan a batch of repos in parallel, bounded by ctx.remaining() without blocking teardown."""
        if not batch:
            return []
        if ctx is not None and ctx.expired():
            for r in batch:
                ctx.note_timeout(r.name, budget=True)
            return [self._unscanned_entry(r, ql) for r in batch]

        pool = _BoundedPool(min(8, len(batch)))
        try:
            fut_map = {pool.submit(self._score_repo, r, ql, terms, ctx): r for r in batch}
            rem = ctx.remaining() if ctx is not None else None
            done, not_done = wait_futures(list(fut_map.keys()), timeout=rem)
            by_name: dict[str, dict] = {}
            for fut in done:
                repo = fut_map[fut]
                try:
                    by_name[repo.name] = fut.result()
                except Exception as exc:
                    log.warning("routing scan failed for %s: %s", repo.name, exc)
                    by_name[repo.name] = self._unscanned_entry(repo, ql)
            if not_done:
                for fut in not_done:
                    fut.cancel()
                    repo = fut_map[fut]
                    if ctx is not None:
                        ctx.note_timeout(repo.name, budget=True)
                    by_name[repo.name] = self._unscanned_entry(repo, ql)
                if ctx is not None:
                    ctx.cancel_active()
            return [by_name[r.name] for r in batch]
        finally:
            pool.close()

    def _order_candidates(self, repos: list[Repo], ql: str) -> tuple[list[Repo], list[Repo]]:
        """Order scannable repos: metadata-matched first, then their related repos,
        then indexed repos, then remaining existing repos."""
        existing = [r for r in repos if r.path.is_dir()]
        missing = [r for r in repos if not r.path.is_dir()]
        meta_scores = {r.name: self._meta_score(r, ql)[0] for r in existing}
        idx_order = {r.name: i for i, r in enumerate(existing)}

        meta_matched = sorted(
            [r for r in existing if meta_scores[r.name] > 0],
            key=lambda r: (-meta_scores[r.name], idx_order[r.name]),
        )
        seen = {r.name for r in meta_matched}
        by_name = {r.name: r for r in existing}
        related_unmatched: list[Repo] = []
        for r in meta_matched:
            for rel_name in self.related(r.name):
                if rel_name in by_name and rel_name not in seen:
                    seen.add(rel_name)
                    related_unmatched.append(by_name[rel_name])

        rest = sorted(
            [r for r in existing if r.name not in seen],
            key=lambda r: (not any(r.path.glob(".codegraph*/codegraph.db")), idx_order[r.name]),
        )
        return meta_matched + related_unmatched + rest, missing

    def _make_batches(self, ordered: list[Repo], ql: str) -> list[list[Repo]]:
        bsize = max(1, self.cfg.route_batch_size)
        if not ordered:
            return []
        meta_matched = [r for r in ordered if self._meta_score(r, ql)[0] > 0]
        cross_hint = any(h in ql for h in CROSS_HINTS)
        batches: list[list[Repo]] = []
        if meta_matched:
            first_n = min(len(meta_matched), bsize)
            if cross_hint and first_n < bsize:
                # Include directly related repos in the first wave for cross-service queries
                first_n = min(len(ordered), max(first_n, min(bsize, len(meta_matched) + 2)))
            batches.append(ordered[:first_n])
            rem = ordered[first_n:]
        else:
            rem = ordered
        for i in range(0, len(rem), bsize):
            batches.append(rem[i:i + bsize])
        return batches

    @staticmethod
    def _batch_effective(scanned_entries: list[dict], terms: list[dict]) -> bool:
        """True when already-scanned repos contain an effective code/filename match,
        so unscoped routing does not need to scan lower-priority batches."""
        if not scanned_entries:
            return False
        if not terms:
            return any(r["score"] > 0 for r in scanned_entries)

        found_all = {m.casefold() for r in scanned_entries for m in r["terms_found"]}
        if not found_all:
            return False

        symbols = [t["text"].casefold() for t in terms if t["kind"] not in ("cjk", "cjk_piece", "word")]
        classes = {t["text"].casefold() for t in terms if t["kind"] == "class"}
        cjk_phrases = [t["text"].casefold() for t in terms if t["kind"] == "cjk"]
        words = [t["text"].casefold() for t in terms if t["kind"] == "word"]
        pieces = {t["text"].casefold() for t in terms if t["kind"] == "cjk_piece"}

        if symbols:
            if not any(s in found_all for s in symbols):
                return False
            has_def = bool(classes) and any(
                Path(h["path"]).stem.casefold() in classes
                for r in scanned_entries
                for h in (r.get("_hits") or []) + (r.get("_path_hits") or [])
            )
            # Only require auxiliary CJK phrases (>=3 chars) when we haven't already found the class definition
            long_cjk = [c for c in cjk_phrases if len(c) >= 3]
            if long_cjk and not has_def and not all(c in found_all for c in long_cjk) and not pieces:
                return False
            if classes and not has_def and not any(r.get("_meta_score", 0) > 0 and r["terms_found"] for r in scanned_entries):
                return False
            return True

        if cjk_phrases:
            # If any whole CJK phrase was missed in phrase mode, let caller either test pieces or expand
            return all(c in found_all for c in cjk_phrases)

        if words:
            return any(w in found_all for w in words)

        if pieces:
            need = min(2, len(pieces))
            return any(
                len({m.casefold() for m in r["terms_found"]} & pieces) >= need
                for r in scanned_entries
            )
        return False

    def route(self, query: str, terms: list[dict], only: list[str] | None = None,
              ctx: _SearchContext | None = None) -> list[dict]:
        """Score configured repos. When `only` is given, strictly restrict to `only`.
        When `only` is omitted and `ctx` is provided, rank candidates by metadata first
        and scan in batches, expanding only when earlier batches lack effective hits."""
        ql = query.lower()
        only_set = set(only) if only else None
        repos = [r for r in self.cfg.repos if only_set is None or r.name in only_set]

        if only_set is not None or ctx is None:
            # Explicit repos (or direct caller without search context): scan specified repos only
            existing = [r for r in repos if r.path.is_dir()]
            missing = [r for r in repos if not r.path.is_dir()]
            out = self._scan_batch(existing, ql, terms, ctx=ctx) + [self._unscanned_entry(r, ql) for r in missing]
            out.sort(key=lambda r: (-r["score"], not r.get("_scanned", False)))
            return out

        ordered, missing = self._order_candidates(repos, ql)
        batches = self._make_batches(ordered, ql)
        scanned_map: dict[str, dict] = {}
        for idx, batch in enumerate(batches):
            if ctx.expired():
                break
            if idx > 0:
                with ctx.lock:
                    ctx.route_expansions += 1
            for entry in self._scan_batch(batch, ql, terms, ctx=ctx):
                scanned_map[entry["repo"]] = entry
            if self._batch_effective([e for e in scanned_map.values() if e.get("_scanned")], terms):
                break

        out = [
            scanned_map[r.name] if r.name in scanned_map else self._unscanned_entry(r, ql)
            for r in ordered
        ] + [self._unscanned_entry(r, ql) for r in missing]
        out.sort(key=lambda r: (-r["score"], not r.get("_scanned", False)))
        return out

    def _route_with_cjk_fallback(self, query: str, terms: list[dict], only: list[str] | None,
                                 ctx: _SearchContext) -> tuple[list[dict], list[dict], str]:
        """Run batched routing plus optional Chinese two-character piece fallback,
        reusing file lists and already-searched term hits in `ctx`."""
        ql = query.lower()
        term_mode = "phrases"
        only_set = set(only) if only else None

        if only_set is not None:
            repos = [r for r in self.cfg.repos if r.name in only_set]
            ctx.candidate_repos = len(repos)
            routing = self.route(query, terms, only, ctx=ctx)
            found = {t.casefold() for r in routing for t in r["terms_found"]}
            missed = [t for t in terms if t["kind"] == "cjk" and t["text"].casefold() not in found]
            pieces = cjk_pieces(missed)
            if pieces and not ctx.expired():
                t_cjk = time.perf_counter()
                ctx.cjk_retry_calls += 1
                terms = [t for t in terms if t not in missed] + pieces
                term_mode = "phrases+chinese_pieces" if found else "chinese_pieces"
                routing = self.route(query, terms, only, ctx=ctx)
                ctx.cjk_retry_ms += (time.perf_counter() - t_cjk) * 1000
            return routing, terms, term_mode

        ordered, missing = self._order_candidates(self.cfg.repos, ql)
        ctx.candidate_repos = len(ordered)
        batches = self._make_batches(ordered, ql)
        scanned_map: dict[str, dict] = {}

        for idx, batch in enumerate(batches):
            if ctx.expired():
                break
            if idx > 0:
                with ctx.lock:
                    ctx.route_expansions += 1
            for entry in self._scan_batch(batch, ql, terms, ctx=ctx):
                scanned_map[entry["repo"]] = entry

            scanned_entries = [e for e in scanned_map.values() if e.get("_scanned")]
            if self._batch_effective(scanned_entries, terms):
                break

            # When Batch 0 matched explicit repo metadata (e.g. keyword "动态建模") but missed
            # a conversational CJK clause verbatim, test 2-char pieces on Batch 0 first before
            # scanning all remaining unrelated repositories.
            if idx == 0 and any(e.get("_meta_score", 0) > 0 for e in scanned_entries) and not ctx.expired():
                found_b0 = {t.casefold() for e in scanned_entries for t in e["terms_found"]}
                missed_b0 = [t for t in terms if t["kind"] == "cjk" and t["text"].casefold() not in found_b0]
                pieces_b0 = cjk_pieces(missed_b0)
                if pieces_b0:
                    t_cjk = time.perf_counter()
                    ctx.cjk_retry_calls += 1
                    cand_terms = [t for t in terms if t not in missed_b0] + pieces_b0
                    rescanned = self._scan_batch(batch, ql, cand_terms, ctx=ctx)
                    ctx.cjk_retry_ms += (time.perf_counter() - t_cjk) * 1000
                    piece_set = {p["text"].casefold() for p in pieces_b0}
                    need = min(2, len(piece_set))
                    strong_b0 = any(
                        len({m.casefold() for m in e["terms_found"]} & piece_set) >= need
                        for e in rescanned if e.get("_scanned")
                    )
                    if strong_b0 and self._batch_effective(rescanned, cand_terms):
                        for entry in rescanned:
                            scanned_map[entry["repo"]] = entry
                        terms = cand_terms
                        term_mode = "phrases+chinese_pieces" if found_b0 else "chinese_pieces"
                        break

        def assemble_routing(smap: dict[str, dict]) -> list[dict]:
            res = [
                smap[r.name] if r.name in smap else self._unscanned_entry(r, ql)
                for r in ordered
            ] + [self._unscanned_entry(r, ql) for r in missing]
            res.sort(key=lambda r: (-r["score"], not r.get("_scanned", False)))
            return res

        routing = assemble_routing(scanned_map)
        found = {t.casefold() for r in routing for t in r["terms_found"]}
        missed = [t for t in terms if t["kind"] == "cjk" and t["text"].casefold() not in found]
        pieces = cjk_pieces(missed)
        if pieces and term_mode == "phrases" and not ctx.expired():
            t_cjk = time.perf_counter()
            ctx.cjk_retry_calls += 1
            terms = [t for t in terms if t not in missed] + pieces
            term_mode = "phrases+chinese_pieces" if found else "chinese_pieces"
            retry_map: dict[str, dict] = {}
            for idx, batch in enumerate(batches):
                if ctx.expired():
                    break
                if idx > 0:
                    with ctx.lock:
                        ctx.route_expansions += 1
                for entry in self._scan_batch(batch, ql, terms, ctx=ctx):
                    retry_map[entry["repo"]] = entry
                if self._batch_effective([e for e in retry_map.values() if e.get("_scanned")], terms):
                    break
            ctx.cjk_retry_ms += (time.perf_counter() - t_cjk) * 1000
            merged_map = dict(scanned_map)
            merged_map.update(retry_map)
            routing = assemble_routing(merged_map)

        return routing, terms, term_mode

    def related(self, name: str, only: set[str] | None = None) -> list[str]:
        repo = self.cfg.repo(name)
        if not repo:
            return []
        rel = [d for d in repo.depends_on if self.cfg.repo(d)]
        for other in self.cfg.repos:
            if other.name == name:
                continue
            if name in other.depends_on or set(other.topics) & set(repo.topics):
                rel.append(other.name)
        out = list(dict.fromkeys(rel))
        return [r for r in out if r in only] if only is not None else out

    # ------------------------------------------------------------ search

    async def _run_sync(self, ctx: _SearchContext, fn, *args, grace: float = 0.0):
        rem = ctx.remaining()
        if rem is not None and rem <= 0:
            ctx.note_timeout(None, budget=True)
            raise TimeoutError("search_code budget exhausted")
        pool = _BoundedPool(1)
        try:
            fut = asyncio.wrap_future(pool.submit(fn, *args))
            wait_to = (rem + grace) if rem is not None else None
            return await (asyncio.wait_for(fut, timeout=wait_to) if wait_to is not None else fut)
        except (asyncio.TimeoutError, TimeoutError):
            ctx.note_timeout(None, budget=True)
            ctx.cancel_active()
            raise TimeoutError("search_code budget exhausted") from None
        finally:
            pool.close()

    async def _explore(self, repo: Repo, query: str, ctx: _SearchContext) -> tuple[list[dict], str | None]:
        if not any(repo.path.glob(".codegraph*/codegraph.db")):
            return [], f"{repo.name}: no CodeGraph index (run `kbw index`)"
        rem = ctx.remaining()
        if rem is not None and rem <= 0:
            ctx.note_timeout(repo.name, budget=True)
            return [], f"{repo.name}: codegraph skipped (search_code budget exhausted)"
        call_to = self.cfg.call_timeout if rem is None else min(self.cfg.call_timeout, rem)
        t_cg = time.perf_counter()
        with ctx.lock:
            ctx.codegraph_calls += 1
        try:
            coro = self.codegraph.call(
                "codegraph_explore", {"query": query, "projectPath": str(repo.path)}, timeout=call_to
            )
            res = await (asyncio.wait_for(coro, timeout=rem) if rem is not None else coro)
        except (asyncio.TimeoutError, TimeoutError) as exc:
            ctx.note_timeout(repo.name, budget=ctx.expired())
            return [], f"{repo.name}: codegraph: {exc or 'timed out'}"
        except Exception as exc:
            return [], f"{repo.name}: codegraph: {exc}"
        finally:
            with ctx.lock:
                ctx.codegraph_ms += (time.perf_counter() - t_cg) * 1000
        return parse_explore(res["text"]), None

    def _build_scope(self, repos: list[str] | None, candidate_names: list[str], ctx: _SearchContext) -> dict:
        partial = ctx.partial
        scanned = list(ctx.scanned_repos)
        scanned_set = set(scanned)
        unscanned = [r for r in candidate_names if r not in scanned_set]
        if partial:
            mode = "partial_budget"
        elif repos:
            mode = "explicit_repos"
        elif unscanned:
            mode = "batched"
        else:
            mode = "full"
        return {
            "mode": mode,
            "partial": partial,
            "budget_ms": round(ctx.budget_s * 1000, 1) if ctx.budget_s is not None else None,
            "budget_exhausted": ctx.budget_exhausted,
            "configured_repos": len(self.cfg.repos),
            "candidate_repos": len(candidate_names),
            "scanned_repos": scanned,
            "unscanned_repos": unscanned,
            "timed_out_repos": sorted(ctx.timed_out_repos),
        }

    async def search(self, query: str, repos: list[str] | None, top_k: int, to_thread=asyncio.to_thread) -> dict:
        if repos:
            unknown = [r for r in repos if not self.cfg.repo(r)]
            if unknown:
                raise ValueError(f"unknown repos: {unknown}; configured: {[r.name for r in self.cfg.repos]}")

        ctx = _SearchContext(self.cfg.search_code_timeout)
        only_set = set(repos) if repos else None
        candidate_names = (
            [r.name for r in self.cfg.repos if r.name in only_set]
            if only_set is not None
            else [r.name for r in self.cfg.repos if r.path.is_dir()]
        )

        terms = extract_terms(query)
        t_route = time.perf_counter()
        try:
            routing, terms, term_mode = await self._run_sync(
                ctx, self._route_with_cjk_fallback, query, terms, repos, ctx, grace=0.08
            )
        except TimeoutError:
            ql = query.lower()
            elig = [r for r in self.cfg.repos if only_set is None or r.name in only_set]
            with ctx.lock:
                done_map = dict(ctx.completed_routing)
            routing = [done_map.get(r.name) or self._unscanned_entry(r, ql) for r in elig]
            routing.sort(key=lambda r: (-r["score"], not r.get("_scanned", False)))
            term_mode = "phrases"
        finally:
            ctx.route_ms = (time.perf_counter() - t_route) * 1000

        texts = [t["text"] for t in terms]
        folded = [t.casefold() for t in texts]
        class_terms = [t["text"] for t in terms if t["kind"] == "class"]
        class_folded = {t.casefold() for t in class_terms}
        degraded, queried, lists, items = [], [], {}, {}

        # Only consider repos that were actually scanned (or explicitly requested) as scored
        scored = [r for r in routing if r["score"] > 0 and (r.get("_scanned") or only_set is not None)]
        if only_set is not None:
            scored = [r for r in scored if r["repo"] in only_set]
        n = self.cfg.expand_top_n

        t_cov = time.perf_counter()
        cov = self.coverage()
        ctx.coverage_ms = (time.perf_counter() - t_cov) * 1000

        base = {
            "query": query,
            "terms": terms,
            "term_mode": term_mode,
            "symbols": [t for t in terms if t["kind"] not in ("cjk", "cjk_piece", "word")],
            "fusion": f"RRF(k={self.cfg.rrf_k}) over per-repo CodeGraph, ripgrep, file-name and definition rankings",
            "index_coverage": cov,
        }

        if not scored and not repos and not ctx.partial:
            # Nothing in the question matches any repo's content, file names, name,
            # package prefix, keywords or topics. Guessing repos here would return
            # confident-looking but unrelated code, so return nothing and say why.
            scope_info = self._build_scope(repos, candidate_names, ctx)
            return {
                **base,
                "routing": _public(routing[:10]),
                "repos_queried": [],
                "expanded": False,
                "cross_service": False,
                "results": [],
                "no_routing_signal": True,
                "hint": ("No configured repository matched this query. Put a class, method, API path, "
                         "topic, config key or an exact phrase from the code or its comments in the query; "
                         "or pass repos=[...] to search specific repositories; or add business keywords "
                         "to that repository in kbw.yaml."),
                "degraded": [] if self._rg else ["ripgrep not installed: exact search unavailable"],
                "repo_states": {},
                "search_scope": scope_info,
                "timings": ctx.timings_dict(),
            }

        async def explore(names: list[str], reason: str) -> None:
            if only_set is not None:
                names = [x for x in names if x in only_set]
            names = [x for x in names if x not in [q["repo"] for q in queried]]
            if not names:
                return
            if ctx.expired():
                degraded.append(f"codegraph skipped for {names}: search_code time budget exhausted")
                return
            got = await asyncio.gather(*[self._explore(self.cfg.repo(x), query, ctx) for x in names])
            for name, (sections, err) in zip(names, got):
                queried.append({"repo": name, "reason": reason, "sections": len(sections)})
                if err:
                    degraded.append(err)
                keys = []
                for s in sections:
                    key = (name, s["path"])
                    keys.append(key)
                    items.setdefault(key, {}).update(
                        lines=[s["start"], s["end"]], symbols=s["symbols"],
                        snippet="\n".join(s["body"]).strip()[:1500])
                lists[f"codegraph:{name}"] = keys

        def sufficient() -> bool:
            sections = sum(q["sections"] for q in queried)
            blob = " ".join(v.get("snippet", "") + v.get("symbols", "") for v in items.values()).casefold()
            return sections >= self.cfg.min_results and (not folded or any(t in blob for t in folded))

        if not ctx.expired():
            if scored:
                await explore([scored[0]["repo"]], "top routed candidate")
            elif repos:
                await explore([r["repo"] for r in routing[:n]], "no routing signal: repositories named by the caller")
        expanded = False
        if scored and not sufficient() and not ctx.expired():
            expanded = True
            more_scored = [r["repo"] for r in scored[:n + 1] if r["repo"] not in [q["repo"] for q in queried]]
            if more_scored:
                with ctx.lock:
                    ctx.codegraph_expansions += 1
                await explore(more_scored, "primary result insufficient: parallel expansion")
        cross = len(scored) >= 2 or any(h in query.lower() for h in CROSS_HINTS)
        if cross and queried and not ctx.expired():
            rel = [r["repo"] for r in scored[1:n + 1]]
            for q in list(queried)[:1]:
                rel += self.related(q["repo"], only=only_set)
            if only_set is not None:
                rel = [r for r in rel if r in only_set]
            rel_unique = [x for x in dict.fromkeys(rel) if x not in [q["repo"] for q in queried]][:n + 1]
            if rel_unique:
                with ctx.lock:
                    ctx.codegraph_expansions += 1
                await explore(rel_unique, "cross-service: related repos queried regardless of primary hits")

        # Exact search & result assembly over every repo touched or routed.
        t_asm = time.perf_counter()
        rg_repos = [
            r for r in dict.fromkeys([q["repo"] for q in queried] + [r["repo"] for r in scored])
            if only_set is None or r in only_set
        ][:MAX_EXACT_REPOS]
        routing_by_name = {r["repo"]: r for r in routing}

        if texts:
            if not self._rg:
                degraded.append("ripgrep not installed: exact search unavailable")
            for name in rg_repos:
                repo = self.cfg.repo(name)
                r_entry = routing_by_name.get(name)
                hits = r_entry.get("_hits") if r_entry is not None else None
                if hits is None:
                    if ctx.expired():
                        continue
                    try:
                        ctx.assemble_calls += 1
                        hits = await self._run_sync(ctx, self.rg, repo, texts, 200, CONTEXT_LINES, ctx)
                    except TimeoutError:
                        hits = []

                per_file: dict[str, list] = {}
                for h in hits or []:
                    per_file.setdefault(h["path"], []).append(h)

                def weight(path: str):
                    hs = per_file[path]
                    return (-(Path(path).stem.casefold() in folded), -len({m for h in hs for m in h["matched"]}),
                            -len(hs), path)

                keys = []
                for path in sorted(per_file, key=weight):
                    hs = per_file[path]
                    key = (name, path)
                    keys.append(key)
                    it = items.setdefault(key, {})
                    it["exact_hits"] = [{"line": h["line"], "text": h["text"]} for h in hs]
                    it["matched_terms"] = sorted({m for h in hs for m in h["matched"]})
                    it.setdefault("lines", [min(h["span"][0] for h in hs), max(h["span"][1] for h in hs)])
                    it.setdefault("snippet", "\n…\n".join(dict.fromkeys(h["context"] for h in hs[:3]))[:1500])
                lists[f"ripgrep:{name}"] = keys[:40]

                # Reuse intra-query file list (`ctx.files`) for class definition and filename rankings
                if class_terms:
                    if name in ctx.files or not ctx.expired():
                        try:
                            ctx.assemble_calls += 1
                            cls_hits = (
                                self.path_hits(repo, class_terms, ctx=ctx)
                                if name in ctx.files
                                else await self._run_sync(ctx, self.path_hits, repo, class_terms, 40, ctx)
                            )
                        except TimeoutError:
                            cls_hits = []
                    else:
                        cls_hits = []
                    named = [
                        p for p in dict.fromkeys(list(per_file) + [h["path"] for h in cls_hits])
                        if Path(p).stem.casefold() in class_folded
                    ]
                else:
                    named = []

                for path in named[:3]:
                    it = items.setdefault((name, path), {})
                    it["definition_of"] = Path(path).stem
                    if not ctx.expired():
                        try:
                            ctx.assemble_calls += 1
                            it["outline"] = await self._run_sync(ctx, self.outline, repo, path)
                        except TimeoutError:
                            it.setdefault("outline", "")
                    else:
                        it.setdefault("outline", self.outline(repo, path))
                    if "snippet" not in it:
                        ctx.assemble_calls += 1
                        it["lines"], it["snippet"] = self._head(repo, path)
                if named:
                    lists[f"definition:{name}"] = [(name, p) for p in named[:3]]

                p_hits = r_entry.get("_path_hits") if r_entry is not None else None
                if p_hits is None:
                    if name in ctx.files:
                        p_hits = self.path_hits(repo, texts, ctx=ctx)
                    elif not ctx.expired():
                        try:
                            ctx.assemble_calls += 1
                            p_hits = await self._run_sync(ctx, self.path_hits, repo, texts, 40, ctx)
                        except TimeoutError:
                            p_hits = []
                    else:
                        p_hits = []

                keys = []
                for h in p_hits or []:
                    key = (name, h["path"])
                    keys.append(key)
                    it = items.setdefault(key, {})
                    it["path_match"] = h["matched"]
                    if "snippet" not in it:
                        ctx.assemble_calls += 1
                        it["lines"], it["snippet"] = self._head(repo, h["path"])
                lists[f"filename:{name}"] = keys

        states: dict[str, dict] = {}
        for name in rg_repos:
            repo = self.cfg.repo(name)
            ctx.assemble_calls += 1
            if name in ctx.git or ctx.expired():
                states[name] = self.repo_state(repo, ctx=ctx)
            else:
                try:
                    states[name] = await self._run_sync(ctx, self.repo_state, repo, False, ctx)
                except TimeoutError:
                    states[name] = self.repo_state(repo, ctx=ctx)

        results = []
        for (name, path), score, ranks in rrf(lists, self.cfg.rrf_k)[:top_k]:
            it = items[(name, path)]
            st = states.get(name) or self.repo_state(self.cfg.repo(name), ctx=ctx)
            results.append({"repo": name, "path": path, "lines": it.get("lines"), "commit": st["commit"],
                            "index_freshness": st["freshness"], "indexed_commit": st["indexed_commit"],
                            "symbols": it.get("symbols"), "matched_terms": it.get("matched_terms", []),
                            "path_match": it.get("path_match", []),
                            "definition_of": it.get("definition_of"), "outline": it.get("outline"),
                            "snippet": it.get("snippet"),
                            "exact_hits": it.get("exact_hits", [])[:5],
                            "rrf_score": round(score, 5), "route_ranks": ranks})
        ctx.assemble_ms = (time.perf_counter() - t_asm) * 1000

        if results and not any(k.startswith("codegraph") and v for k, v in lists.items()):
            degraded.append("results come from exact text search only (no call graph or dependencies)")

        scope_info = self._build_scope(repos, candidate_names, ctx)
        if scope_info["partial"]:
            reason_parts = []
            if ctx.budget_exhausted and ctx.budget_s is not None:
                reason_parts.append(f"search_code time budget ({ctx.budget_s:g}s) exhausted")
            if scope_info["timed_out_repos"]:
                reason_parts.append(f"timed out on {scope_info['timed_out_repos']}")
            degraded.append(
                f"partial results ({', '.join(reason_parts) or 'timeout'}): "
                f"scanned {len(scope_info['scanned_repos'])}/{scope_info['candidate_repos']} candidate repos"
            )

        timings = ctx.timings_dict()
        log.info(
            "search_code total=%.1fms route=%.1fms rg=%.1fms(%d calls,%d hits) "
            "files=%.1fms(%d calls,%d hits) cjk_retry=%.1fms(%d) cg=%.1fms(%d) "
            "asm=%.1fms candidates=%d scanned=%d timeouts=%d expansions=%d partial=%s",
            timings["total_ms"], timings["route_ms"], timings["rg_ms"], timings["rg_calls"],
            timings["rg_cache_hits"], timings["rg_files_ms"], timings["rg_files_calls"],
            timings["rg_files_cache_hits"], timings["cjk_retry_ms"], timings["cjk_retry_calls"],
            timings["codegraph_ms"], timings["codegraph_calls"], timings["assemble_ms"],
            timings["candidate_repos"], timings["scanned_repos"], timings["timeouts"],
            timings["expansions"], scope_info["partial"],
        )

        out = {
            **base,
            "routing": _public(routing[:10]),
            "repos_queried": queried,
            "expanded": expanded,
            "cross_service": cross,
            "results": results,
            "no_routing_signal": not scored and not scope_info["partial"],
            "degraded": degraded,
            "repo_states": states,
            "search_scope": scope_info,
            "timings": timings,
        }
        if not results:
            out["hint"] = (
                "Search stopped early due to time budget; narrow `repos` or use a more specific symbol."
                if scope_info["partial"]
                else "No file matched. Try an exact identifier or phrase that appears in the code."
            )
        return out

    @staticmethod
    def _head(repo: Repo, rel: str, lines: int = 25) -> tuple[list[int], str]:
        """First lines of a file matched by name only, so the caller sees what it is."""
        try:
            with open(repo.path / rel, encoding="utf-8", errors="replace") as fh:
                got = [fh.readline().rstrip("\r\n")[:300] for _ in range(lines)]
        except OSError:
            return [None, None], ""
        while got and not got[-1]:
            got.pop()
        return [1, len(got)], "\n".join(f"{i}\t{t}" for i, t in enumerate(got, 1))
