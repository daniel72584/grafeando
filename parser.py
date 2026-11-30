import atexit
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from typing import Dict, List, Any, Optional, Tuple
from parsers import (
    PythonParser, TypeScriptParser, JavaScriptParser, GoParser, JavaParser,
    JsonParser, SqlParser, MarkdownParser, CsvParser, PdfParser
)

_RESULT_KEYS = (
    "files", "classes", "functions", "contains",
    "calls", "injects", "renders", "implements",
    "decorators", "imports"
)

_worker_code_parser: Optional["CodeParser"] = None
_shared_pool: Optional[ProcessPoolExecutor] = None
_shared_pool_workers: int = 0

# Minimum file count to spawn a cold worker pool; once warm, even smaller batches benefit.
_COLD_PARALLEL_THRESHOLD = int(os.environ.get("GRAFEANDO_PARALLEL_MIN_FILES", "64"))
_WARM_PARALLEL_THRESHOLD = 16


def _init_parser_worker() -> None:
    """Initializes an isolated CodeParser (and C tree-sitter instances) per worker process."""
    global _worker_code_parser
    _worker_code_parser = CodeParser()


def _parse_file_batch(task: Tuple[List[str], Optional[str]]) -> List[Dict[str, List[Dict[str, Any]]]]:
    """Worker entrypoint: parses a slice of files sequentially inside the worker process."""
    global _worker_code_parser
    if _worker_code_parser is None:
        _worker_code_parser = CodeParser()
    file_batch, base_dir = task
    return [_worker_code_parser.parse_file(fp, base_dir=base_dir) for fp in file_batch]


def _shutdown_shared_pool() -> None:
    global _shared_pool, _shared_pool_workers
    if _shared_pool is not None:
        try:
            _shared_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        _shared_pool = None
        _shared_pool_workers = 0


atexit.register(_shutdown_shared_pool)


def _get_shared_pool(workers: int) -> ProcessPoolExecutor:
    global _shared_pool, _shared_pool_workers
    if _shared_pool is None or _shared_pool_workers != workers:
        _shutdown_shared_pool()
        _shared_pool = ProcessPoolExecutor(
            max_workers=workers,
            initializer=_init_parser_worker,
        )
        _shared_pool_workers = workers
    return _shared_pool

SUPPORTED_EXTENSIONS_META = [
    {"ext": ".py", "language": "Python", "details": "Classes, functions, FastAPI endpoints & Depends"},
    {"ext": ".ts", "language": "TypeScript", "details": "NestJS controllers/services/DI, interfaces, calls"},
    {"ext": ".tsx", "language": "React TSX", "details": "Components, JSX render hierarchy, hooks"},
    {"ext": ".js", "language": "JavaScript", "details": "ES/CommonJS modules, classes, functions"},
    {"ext": ".jsx", "language": "React JSX", "details": "Components, JSX render trees, hooks"},
    {"ext": ".mjs", "language": "JavaScript (ESM)", "details": "ES modules, functions, calls"},
    {"ext": ".cjs", "language": "JavaScript (CJS)", "details": "CommonJS modules, functions, calls"},
    {"ext": ".go", "language": "Go", "details": "Structs, interfaces, receiver methods, calls"},
    {"ext": ".java", "language": "Java", "details": "Spring Boot controllers/services, @Autowired, interfaces"},
    {"ext": ".sql", "language": "SQL", "details": "CREATE TABLE, foreign keys, SELECT/DML queries"},
    {"ext": ".json", "language": "JSON", "details": "package.json dependencies, OpenAPI/Swagger endpoints, config"},
    {"ext": ".md", "language": "Markdown", "details": "Document sections, headings, internal file links"},
    {"ext": ".csv", "language": "CSV", "details": "Datasets, column schemas, *_id foreign key links"},
    {"ext": ".pdf", "language": "PDF", "details": "Document structure, pages, extracted URLs"},
]


class CodeParser:
    def __init__(self):
        self.parsers = {
            ".py": PythonParser(),
            ".ts": TypeScriptParser(),
            ".tsx": TypeScriptParser(),
            ".js": JavaScriptParser(),
            ".jsx": JavaScriptParser(),
            ".mjs": JavaScriptParser(),
            ".cjs": JavaScriptParser(),
            ".go": GoParser(),
            ".java": JavaParser(),
            ".json": JsonParser(),
            ".sql": SqlParser(),
            ".md": MarkdownParser(),
            ".csv": CsvParser(),
            ".pdf": PdfParser()
        }
        self.ignored_dirs = {
            "venv", "env", "__pycache__", "build", "dist",
            "node_modules", ".next", "target", "vendor", ".git", "real_test_repos",
            "graphify-out", "coverage"
        }

    def is_supported_file(self, file_path: str) -> bool:
        ext = os.path.splitext(file_path)[1].lower()
        return ext in self.parsers

    def parse_file(
        self,
        file_path: str,
        base_dir: Optional[str] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        ext = os.path.splitext(file_path)[1].lower()
        parser = self.parsers.get(ext)

        empty_res = {
            "files": [], "classes": [], "functions": [], "contains": [],
            "calls": [], "injects": [], "renders": [], "implements": [],
            "decorators": [], "imports": []
        }

        if not parser:
            return empty_res

        try:
            with open(file_path, "rb") as f:
                code_bytes = f.read()
            return parser.parse_file(file_path, code_bytes, base_dir=base_dir)
        except Exception as e:
            print(f"Error reading file {file_path}: {e}")
            return empty_res

    def find_project_root(self, path: str = ".") -> str:
        """Finds the true project root by looking upwards for markers (.git, package.json, go.mod, etc.)."""
        current = os.path.abspath(path)
        markers = {".git", "package.json", "go.mod", "pom.xml", "Cargo.toml", "pyproject.toml", "setup.py"}

        while current and current != os.path.dirname(current):
            if any(os.path.exists(os.path.join(current, marker)) for marker in markers):
                return current
            current = os.path.dirname(current)
        return os.path.abspath(path)

    def parse_files(
        self,
        file_paths: List[str],
        base_dir: Optional[str] = None,
        max_workers: Optional[int] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Parses a deterministic list of file paths (optionally in parallel across worker processes)
        and merges AST outputs in the exact input order so symbol maps remain 100% identical.
        """
        combined_data: Dict[str, List[Dict[str, Any]]] = {k: [] for k in _RESULT_KEYS}
        total = len(file_paths)
        if total == 0:
            return combined_data

        is_main_proc = multiprocessing.current_process().name == "MainProcess"
        explicit_workers = max_workers is not None
        if max_workers is None:
            env_w = int(os.environ.get("GRAFEANDO_WORKERS", "0") or "0")
            workers = env_w if env_w > 0 else min(8, os.cpu_count() or 1)
            threshold = _WARM_PARALLEL_THRESHOLD if _shared_pool is not None else _COLD_PARALLEL_THRESHOLD
            use_parallel = is_main_proc and workers > 1 and total >= threshold
        else:
            workers = max(1, max_workers)
            use_parallel = is_main_proc and explicit_workers and workers > 1 and total > 1

        ordered_results: Optional[List[Dict[str, List[Dict[str, Any]]]]] = None
        if use_parallel:
            active_workers = min(workers, total)
            batches = [(file_paths[w::active_workers], base_dir) for w in range(active_workers)]
            try:
                pool = _get_shared_pool(workers)
                batch_outputs = list(pool.map(_parse_file_batch, batches))
                ordered_results = [None] * total  # type: ignore[list-item]
                for w, batch_res in enumerate(batch_outputs):
                    ordered_results[w::active_workers] = batch_res
            except Exception:
                _shutdown_shared_pool()
                ordered_results = None

        if ordered_results is None:
            ordered_results = [self.parse_file(fp, base_dir=base_dir) for fp in file_paths]

        for res in ordered_results:
            for key in _RESULT_KEYS:
                items = res.get(key)
                if items:
                    combined_data[key].extend(items)

        return combined_data

    def parse_directory(
        self,
        root_dir: str,
        relative_to_root: bool = False,
        max_workers: Optional[int] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        abs_root = os.path.abspath(root_dir)
        base_dir = abs_root if relative_to_root else None

        # Parse .gitignore entries if present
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

        all_ignored = self.ignored_dirs.union(extra_ignores)
        supported = self.parsers
        candidate_files: List[str] = []

        for dirpath, dirnames, filenames in os.walk(abs_root):
            dirnames[:] = sorted(
                d for d in dirnames
                if (d == ".agents" or not d.startswith(".")) and d not in all_ignored
            )
            for f in sorted(filenames):
                ext = os.path.splitext(f)[1].lower()
                if ext in supported:
                    candidate_files.append(os.path.join(dirpath, f))

        return self.parse_files(candidate_files, base_dir=base_dir, max_workers=max_workers)
