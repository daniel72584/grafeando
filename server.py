import os
import sys
from pathlib import Path
from typing import Dict, Any

_pkg_root = str(Path(__file__).parent.resolve())
if _pkg_root not in sys.path:
    sys.path.insert(0, _pkg_root)

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    from mcp.server.mcpserver import MCPServer as FastMCP

try:
    from grafeando.parser import CodeParser
    from grafeando.graph_engine import GraphEngine
except ImportError:
    from parser import CodeParser
    from graph_engine import GraphEngine

# Initialize MCP Server
mcp = FastMCP("grafeando")

# Initialize Parser & Graph Database
code_parser = CodeParser()
_graph_db = None
_explicit_db_bound = False

def get_graph_db() -> GraphEngine:
    global _graph_db
    if _graph_db is None:
        cwd_db = os.path.abspath(".grafeando_db")
        if os.path.exists(cwd_db):
            _graph_db = GraphEngine(cwd_db)
        else:
            default_dir = os.path.expanduser("~")
            _graph_db = GraphEngine(os.path.join(default_dir, ".grafeando_db"))
    return _graph_db


import hashlib
import time
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, Optional, Tuple

_BG_SYNC_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="grafeando-sync")
_index_cache: Dict[str, Tuple[str, int, Dict[str, int]]] = {}
_last_sync_check_mem: Dict[str, float] = {}


def _compute_workspace_fingerprint(root_path: str) -> str:
    """Computes a fast deterministic SHA-256 fingerprint over supported source files (path, mtime_ns, size)."""
    abs_root = os.path.abspath(root_path)
    extra_ignores = set()
    gitignore_path = os.path.join(abs_root, ".gitignore")
    if os.path.exists(gitignore_path):
        try:
            with open(gitignore_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        clean_entry = line.strip("/").rstrip("/*")
                        if clean_entry:
                            extra_ignores.add(clean_entry)
        except Exception:
            pass

    all_ignored = code_parser.ignored_dirs.union(extra_ignores)
    supported = code_parser.parsers
    hasher = hashlib.sha256()

    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = sorted(
            d for d in dirnames
            if (d == ".agents" or not d.startswith(".")) and d not in all_ignored
        )
        for fname in sorted(filenames):
            ext = os.path.splitext(fname)[1].lower()
            if ext in supported:
                full_path = os.path.join(dirpath, fname)
                try:
                    st = os.stat(full_path)
                    rel = os.path.relpath(full_path, abs_root)
                    hasher.update(f"{rel}:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8", errors="replace"))
                except OSError:
                    pass

    return hasher.hexdigest()


def _try_pull_git_repo(repo_dir: str) -> Tuple[bool, str]:
    """Pulls upstream updates in repo_dir if it is a clean git repo behind its upstream branch."""
    if not os.path.exists(os.path.join(repo_dir, ".git")):
        return False, ""
    try:
        subprocess.run(["git", "fetch", "--quiet"], cwd=repo_dir, timeout=5, capture_output=True)
        upstream_ref = "@{u}"
        has_upstream = subprocess.run(
            ["git", "rev-parse", "--verify", "@{u}"],
            cwd=repo_dir,
            timeout=2,
            capture_output=True,
        ).returncode == 0
        if not has_upstream:
            for branch in ("origin/main", "origin/master"):
                if subprocess.run(
                    ["git", "rev-parse", "--verify", branch],
                    cwd=repo_dir,
                    timeout=2,
                    capture_output=True,
                ).returncode == 0:
                    upstream_ref = branch
                    has_upstream = True
                    break
        if not has_upstream:
            return False, ""

        behind_res = subprocess.run(
            ["git", "rev-list", "--count", f"HEAD..{upstream_ref}"],
            cwd=repo_dir,
            timeout=2,
            capture_output=True,
            text=True,
        )
        behind = int(behind_res.stdout.strip() or 0) if behind_res.returncode == 0 else 0
        if behind <= 0:
            return False, ""

        status_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_dir,
            timeout=2,
            capture_output=True,
            text=True,
        )
        if status_res.stdout.strip():
            return False, "Working tree has uncommitted changes."

        pull_proc = subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=repo_dir,
            timeout=10,
            capture_output=True,
            text=True,
        )
        if pull_proc.returncode == 0:
            return True, pull_proc.stdout.strip()
        return False, pull_proc.stderr.strip()
    except Exception as exc:
        return False, str(exc)


def check_repo_sync_weekly(repo_path: str, interval_days: int = 7) -> Optional[str]:
    """
    Checks if 7+ days have elapsed since last sync verification.
    If so, performs a lightweight, non-blocking check against upstream remote.
    Returns a sync notice if the local repository is behind upstream.
    """
    git_dir = os.path.join(repo_path, ".git")
    if not os.path.exists(git_dir):
        return None

    stamp_file = os.path.join(git_dir, "grafeando_sync_check")
    now = time.time()
    mem_last = _last_sync_check_mem.get(repo_path, 0.0)
    if now - mem_last < interval_days * 86400:
        return None
    if os.path.exists(stamp_file):
        try:
            with open(stamp_file, "r") as f:
                last_time = float(f.read().strip())
                if now - last_time < interval_days * 86400:
                    _last_sync_check_mem[repo_path] = last_time
                    return None
        except Exception:
            pass
    _last_sync_check_mem[repo_path] = now

    try:
        # Non-blocking fetch with 3-second timeout
        subprocess.run(["git", "fetch", "--quiet"], cwd=repo_path, timeout=3, capture_output=True)

        upstream_ref = "@{u}"
        has_upstream = subprocess.run(
            ["git", "rev-parse", "--verify", "@{u}"],
            cwd=repo_path,
            timeout=2,
            capture_output=True
        ).returncode == 0

        if not has_upstream:
            for branch in ("origin/main", "origin/master"):
                if subprocess.run(
                    ["git", "rev-parse", "--verify", branch],
                    cwd=repo_path,
                    timeout=2,
                    capture_output=True
                ).returncode == 0:
                    upstream_ref = branch
                    has_upstream = True
                    break

        if has_upstream:
            res = subprocess.run(
                ["git", "rev-list", "--count", f"HEAD..{upstream_ref}"],
                cwd=repo_path,
                timeout=2,
                capture_output=True,
                text=True
            )
            if res.returncode == 0:
                behind_count = int(res.stdout.strip() or 0)
                try:
                    with open(stamp_file, "w") as f:
                        f.write(str(now))
                except Exception:
                    pass

                if behind_count > 0:
                    return (
                        f"💡 Weekly Sync Notice: Local branch is behind {upstream_ref} by {behind_count} commit(s). "
                        "Run 'git pull' or call 'check_repo_sync(auto_pull=True)' to stay updated."
                    )

        try:
            with open(stamp_file, "w") as f:
                f.write(str(now))
        except Exception:
            pass
    except Exception:
        pass

    return None


@mcp.tool()
def index_codebase(path: str = ".") -> str:
    """
    Parses source files in the given directory across supported languages:
    Python (.py), TypeScript/JavaScript (.ts, .tsx, .js, .jsx - NestJS & React),
    Go (.go), Java (.java), SQL (.sql), Markdown (.md), CSV (.csv), PDF (.pdf), and JSON (.json).
    Ingests extracted entities, call graphs, component render trees, and dependency injections into LadybugDB.
    Automatically verifies weekly repository freshness against remote upstream.
    """
    global _explicit_db_bound
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path):
        return f"Error: Path '{path}' does not exist."

    # Automatically resolve true project root if inside a nested subfolder
    root_path = code_parser.find_project_root(abs_path)

    # Run weekly upstream freshness check concurrently so git fetch never blocks AST parsing
    sync_future = _BG_SYNC_POOL.submit(check_repo_sync_weekly, root_path)

    db_path = os.path.join(root_path, ".grafeando_db")
    db = get_graph_db()
    _explicit_db_bound = True
    fingerprint = _compute_workspace_fingerprint(root_path)

    cached = _index_cache.get(root_path)
    if cached is not None and os.path.exists(db_path):
        cached_fp, cached_db_mtime, stats = cached
        try:
            current_db_mtime = os.stat(db_path).st_mtime_ns
        except OSError:
            current_db_mtime = -1

        if cached_fp == fingerprint and cached_db_mtime == current_db_mtime:
            if os.path.abspath(db.db_path) != os.path.abspath(db_path):
                db.reset_database(db_path)
            sync_notice = sync_future.result()
            msg = (
                f"Successfully indexed codebase at '{abs_path}'. "
                f"Ingested {stats['files']} files, {stats['classes']} classes/structs, "
                f"{stats['functions']} functions/methods/components, {stats['calls']} calls, "
                f"{stats['renders']} React JSX renders, and {stats['injects']} DI injections into LadybugDB graph."
            )
            if sync_notice:
                msg += f"\n\n{sync_notice}"
            return msg

    if os.path.abspath(db.db_path) != os.path.abspath(db_path):
        db.reset_database(db_path)
    db.clear_data()

    # Parallel AST scan + deterministic merge
    parsed_data = code_parser.parse_directory(root_path)

    # Batched UNWIND graph ingestion
    db.ingest_parse_data(parsed_data)

    stats = {
        "files": len(parsed_data.get("files", [])),
        "classes": len(parsed_data.get("classes", [])),
        "functions": len(parsed_data.get("functions", [])),
        "calls": len(parsed_data.get("calls", [])),
        "renders": len(parsed_data.get("renders", [])),
        "injects": len(parsed_data.get("injects", [])),
    }

    try:
        db_mtime_ns = os.stat(db_path).st_mtime_ns if os.path.exists(db_path) else -1
        _index_cache[root_path] = (fingerprint, db_mtime_ns, stats)
    except OSError:
        pass

    sync_notice = sync_future.result()

    msg = (
        f"Successfully indexed codebase at '{abs_path}'. "
        f"Ingested {stats['files']} files, {stats['classes']} classes/structs, "
        f"{stats['functions']} functions/methods/components, {stats['calls']} calls, "
        f"{stats['renders']} React JSX renders, and {stats['injects']} DI injections into LadybugDB graph."
    )
    if sync_notice:
        msg += f"\n\n{sync_notice}"

    return msg


@mcp.tool()
def check_repo_sync(path: str = ".", auto_pull: bool = False) -> Dict[str, Any]:
    """
    Verifies if the local repository (and the Grafeando MCP engine clone when auto_pull=True)
    is in sync with its upstream remote branch (origin/main).
    Optionally pulls changes (auto_pull=True) if working tree is clean.
    """
    abs_path = os.path.abspath(path)
    root_path = code_parser.find_project_root(abs_path)
    git_dir = os.path.join(root_path, ".git")

    engine_pulled = False
    if auto_pull and os.path.abspath(_pkg_root) != os.path.abspath(root_path):
        engine_pulled, _ = _try_pull_git_repo(_pkg_root)

    if not os.path.exists(git_dir):
        res_non_git: Dict[str, Any] = {
            "is_git_repo": False,
            "status": "Not a git repository.",
            "is_up_to_date": True,
        }
        if engine_pulled:
            res_non_git["grafeando_engine_pulled"] = True
        return res_non_git

    try:
        subprocess.run(["git", "fetch", "--quiet"], cwd=root_path, timeout=5, capture_output=True)

        upstream_ref = "@{u}"
        has_upstream = subprocess.run(
            ["git", "rev-parse", "--verify", "@{u}"],
            cwd=root_path,
            timeout=2,
            capture_output=True
        ).returncode == 0

        if not has_upstream:
            for branch in ("origin/main", "origin/master"):
                if subprocess.run(
                    ["git", "rev-parse", "--verify", branch],
                    cwd=root_path,
                    timeout=2,
                    capture_output=True
                ).returncode == 0:
                    upstream_ref = branch
                    has_upstream = True
                    break

        if not has_upstream:
            return {
                "is_git_repo": True,
                "status": "No remote upstream tracking branch detected.",
                "is_up_to_date": True
            }

        behind_res = subprocess.run(
            ["git", "rev-list", "--count", f"HEAD..{upstream_ref}"],
            cwd=root_path,
            timeout=2,
            capture_output=True,
            text=True
        )
        ahead_res = subprocess.run(
            ["git", "rev-list", "--count", f"{upstream_ref}..HEAD"],
            cwd=root_path,
            timeout=2,
            capture_output=True,
            text=True
        )

        behind_count = int(behind_res.stdout.strip() or 0) if behind_res.returncode == 0 else 0
        ahead_count = int(ahead_res.stdout.strip() or 0) if ahead_res.returncode == 0 else 0

        pull_executed = False
        pull_message = ""

        if auto_pull and behind_count > 0:
            status_res = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=root_path,
                timeout=2,
                capture_output=True,
                text=True
            )
            if status_res.stdout.strip():
                pull_message = "Cannot auto-pull: working tree has uncommitted changes. Please commit or stash first."
            else:
                pull_proc = subprocess.run(
                    ["git", "pull", "--ff-only"],
                    cwd=root_path,
                    timeout=10,
                    capture_output=True,
                    text=True
                )
                pull_executed = pull_proc.returncode == 0
                pull_message = pull_proc.stdout.strip() if pull_executed else pull_proc.stderr.strip()
                if pull_executed:
                    behind_count = 0
                    _index_cache.pop(root_path, None)

        result: Dict[str, Any] = {
            "is_git_repo": True,
            "upstream": upstream_ref,
            "behind_commits": behind_count,
            "ahead_commits": ahead_count,
            "is_up_to_date": behind_count == 0,
            "auto_pulled": pull_executed,
            "message": pull_message or ("Repository is up to date." if behind_count == 0 else f"Behind by {behind_count} commit(s).")
        }
        if engine_pulled:
            result["grafeando_engine_pulled"] = True
        return result

    except Exception as e:
        return {
            "is_git_repo": True,
            "error": str(e),
            "is_up_to_date": False
        }


@mcp.tool()
def get_blast_radius(symbol_name: str, depth: int = 3) -> Dict[str, Any]:
    """
    Calculates the blast radius of changing a function, component, or class.
    Traverses dependent callers, rendered React parent components, and injected NestJS/Spring services up to `depth` levels deep.
    """
    db = get_graph_db()
    cwd_db = os.path.abspath(".grafeando_db")
    if not _explicit_db_bound and db.db_path != ":memory:" and os.path.exists(cwd_db) and os.path.abspath(db.db_path) != cwd_db:
        db.reset_database(cwd_db)

    callers, injections = db.consult_symbol(symbol_name=symbol_name, depth=depth)

    return {
        "target_symbol": symbol_name,
        "depth": depth,
        "impacted_callers_count": len(callers),
        "impacted_callers": callers,
        "dependent_injections_count": len(injections),
        "dependent_injections": injections
    }


@mcp.tool()
def export_graph_html(output_file: str = "grafeando-graph.html") -> str:
    """
    Exports the indexed AST code graph into a standalone interactive HTML visualizer
    with physics simulation, multi-select category filters, node limit controls (1k default),
    instant search, and node neighborhood / blast radius inspector.
    """
    db = get_graph_db()
    cwd_db = os.path.abspath(".grafeando_db")
    if not _explicit_db_bound and db.db_path != ":memory:" and os.path.exists(cwd_db) and os.path.abspath(db.db_path) != cwd_db:
        db.reset_database(cwd_db)

    out_path = db.export_graph_html(output_file)
    return f"Successfully generated interactive HTML graph explorer at: {out_path}"


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

