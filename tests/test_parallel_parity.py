from pathlib import Path
from parser import CodeParser
from graph_engine import GraphEngine
import server


def test_parallel_vs_sequential_parse_exact_parity(tmp_path: Path):
    """Parallel AST scanning must return element-for-element identical output to sequential scanning."""
    # Create multiple files including duplicate short function names ('helper') across files
    for idx in range(12):
        mod_file = tmp_path / f"mod_{idx:02d}.py"
        mod_file.write_text(
            f"class Service{idx}:\n"
            f"    def run_{idx}(self):\n"
            f"        return helper()\n\n"
            f"def helper():\n"
            f"    return {idx}\n",
            encoding="utf-8",
        )

    ts_file = tmp_path / "App.tsx"
    ts_file.write_text(
        "export function ChildBadge() { return <span>ok</span>; }\n"
        "export function AppView() { return <div><ChildBadge /></div>; }\n",
        encoding="utf-8",
    )

    cp = CodeParser()
    seq_data = cp.parse_directory(str(tmp_path), relative_to_root=True, max_workers=1)
    par_data = cp.parse_directory(str(tmp_path), relative_to_root=True, max_workers=4)

    assert seq_data == par_data


def test_batched_create_vs_merge_and_parallel_consult_parity(tmp_path: Path):
    """Empty-DB UNWIND CREATE, incremental UNWIND MERGE, and 4-way consult_symbol must match identically."""
    cp = CodeParser()
    src = tmp_path / "svc.py"
    src.write_text(
        "class Repo:\n"
        "    def fetch_item(self):\n"
        "        return 42\n\n"
        "def service_call():\n"
        "    r = Repo()\n"
        "    return r.fetch_item()\n\n"
        "def api_handler():\n"
        "    return service_call()\n",
        encoding="utf-8",
    )

    parsed = cp.parse_directory(str(tmp_path), relative_to_root=True, max_workers=2)

    # 1. Fresh DB (UNWIND CREATE path)
    db_create = GraphEngine(":memory:")
    db_create.ingest_parse_data(parsed)

    # 2. Pre-populated DB (UNWIND MERGE path + idempotency check)
    db_merge = GraphEngine(":memory:")
    db_merge.conn.execute("CREATE (:File {id: '__seed__', path: '__seed__', language: 'seed'})")
    db_merge.ingest_parse_data(parsed)
    db_merge.ingest_parse_data(parsed)  # Duplicate ingest must be idempotent
    db_merge.conn.execute("MATCH (fl:File {id: '__seed__'}) DETACH DELETE fl")

    data_create = db_create.export_graph_data()
    data_merge = db_merge.export_graph_data()

    assert sorted(data_create["nodes"], key=lambda n: n["id"]) == sorted(data_merge["nodes"], key=lambda n: n["id"])
    assert sorted(data_create["edges"], key=lambda e: (e["from"], e["to"], e["type"])) == sorted(
        data_merge["edges"], key=lambda e: (e["from"], e["to"], e["type"])
    )

    callers_direct = db_create.get_blast_radius("fetch_item", depth=3)
    inj_direct = db_create.get_injection_dependencies("fetch_item")
    callers_wave, inj_wave = db_create.consult_symbol("fetch_item", depth=3)

    assert callers_direct == callers_wave
    assert inj_direct == inj_wave
    caller_names = {c["name"] for c in callers_wave}
    assert {"service_call", "api_handler"}.issubset(caller_names)


def test_index_codebase_fingerprint_cache_and_invalidation(tmp_path: Path):
    """index_codebase should reuse unchanged workspace cache and re-index as soon as a file changes."""
    f1 = tmp_path / "alpha.py"
    f1.write_text("def alpha():\n    return 1\n", encoding="utf-8")

    msg1 = server.index_codebase(str(tmp_path))
    msg2 = server.index_codebase(str(tmp_path))
    assert "Ingested 1 files" in msg1
    assert msg1 == msg2

    f2 = tmp_path / "beta.py"
    f2.write_text("def beta():\n    return alpha()\n", encoding="utf-8")
    msg3 = server.index_codebase(str(tmp_path))
    assert "Ingested 2 files" in msg3


def test_sync_rule_present_in_agents_and_skill():
    repo_root = Path(__file__).resolve().parent.parent
    agents_md = (repo_root / ".agents" / "AGENTS.md").read_text(encoding="utf-8")
    skill_md = (repo_root / ".agents" / "skills" / "grafeando" / "SKILL.md").read_text(encoding="utf-8")
    cli_py = (repo_root / "cli.py").read_text(encoding="utf-8")

    assert 'check_repo_sync(path=".", auto_pull=True)' in agents_md
    assert 'check_repo_sync(path=".", auto_pull=True)' in skill_md
    assert 'check_repo_sync(path=".", auto_pull=True)' in cli_py
