import os
import json
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Any, Optional, Tuple
try:
    import ladybug as lb
except ImportError:
    try:
        import kuzu as lb
    except ImportError:
        raise ImportError("Ladybug graph engine not found. Please run 'pip install ladybug'.")

_QUERY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="grafeando-read")
_INGEST_BATCH_SIZE = 5000


class GraphEngine:
    def __init__(self, db_path: str = ""):
        """
        Initializes LadybugDB graph database. If db_path is empty, defaults to .grafeando_db in working dir or GRAFEANDO_DB_PATH.
        """
        if not db_path:
            cwd = os.getcwd()
            if cwd == "/" or not os.access(cwd, os.W_OK):
                cwd = os.path.expanduser("~")
            db_path = os.environ.get("GRAFEANDO_DB_PATH", os.path.join(cwd, ".grafeando_db"))
        self.db_path = ":memory:" if db_path == ":memory:" else os.path.abspath(db_path)
        self._query_lock = threading.Lock()
        self._read_conns: Optional[List[Any]] = None
        self._init_db()

    def _init_db(self):
        self._read_conns = None
        if self.db_path and self.db_path != ":memory:":
            db_dir = os.path.dirname(self.db_path)
            if db_dir and not os.path.exists(db_dir):
                try:
                    os.makedirs(db_dir, exist_ok=True)
                except Exception:
                    pass
            try:
                self.db = lb.Database(self.db_path)
            except Exception as exc:
                err_msg = str(exc).lower()
                if "lock" in err_msg:
                    # Another Grafeando process holds the DB lock; fall back to in-memory without deleting its DB file
                    self.db_path = ":memory:"
                    self.db = lb.Database(":memory:")
                else:
                    # If opening legacy Kùzu or incompatible database format fails, reset file cleanly
                    try:
                        if os.path.isdir(self.db_path):
                            import shutil
                            shutil.rmtree(self.db_path, ignore_errors=True)
                        elif os.path.isfile(self.db_path):
                            os.remove(self.db_path)
                        self.db = lb.Database(self.db_path)
                    except Exception:
                        self.db_path = ":memory:"
                        self.db = lb.Database(":memory:")
        else:
            self.db = lb.Database(":memory:")
        self.conn = lb.Connection(self.db)
        self._create_schema()

    def _get_read_conns(self, count: int) -> List[Any]:
        if self._read_conns is None or len(self._read_conns) < count:
            self._read_conns = [lb.Connection(self.db) for _ in range(max(4, count))]
        return self._read_conns

    def _execute_parallel_reads(self, queries: List[Tuple[str, Dict[str, Any]]]) -> List[List[Any]]:
        """
        Executes independent read-only Cypher queries concurrently across pre-allocated LadybugDB connections,
        returning row lists in the exact input order for deterministic merging.
        """
        if not queries:
            return []

        with self._query_lock:
            conns = self._get_read_conns(len(queries))

            def _run_one(item: Tuple[int, Tuple[str, Dict[str, Any]]]) -> List[Any]:
                idx, (cypher, params) = item
                rows: List[Any] = []
                try:
                    res = conns[idx].execute(cypher, params)
                    while res.has_next():
                        rows.append(res.get_next())
                except Exception:
                    pass
                return rows

            return list(_QUERY_POOL.map(_run_one, enumerate(queries)))

    def _create_schema(self):
        # Create Node Tables
        tables_to_create = [
            "CREATE NODE TABLE File(id STRING, path STRING, language STRING, PRIMARY KEY (id));",
            "CREATE NODE TABLE Class(id STRING, name STRING, file_path STRING, category STRING, PRIMARY KEY (id));",
            "CREATE NODE TABLE Function(id STRING, name STRING, qualified_name STRING, file_path STRING, start_line INT64, category STRING, PRIMARY KEY (id));",
            "CREATE NODE TABLE Decorator(id STRING, name STRING, target_id STRING, file_path STRING, PRIMARY KEY (id));",
            "CREATE REL TABLE IMPORTS(FROM File TO File);",
            "CREATE REL TABLE CONTAINS(FROM Class TO Function);",
            "CREATE REL TABLE CALLS(FROM Function TO Function, FROM Function TO Class);",
            "CREATE REL TABLE INJECTS(FROM Class TO Class, FROM Function TO Function, FROM Function TO Class);",
            "CREATE REL TABLE RENDERS(FROM Function TO Function);",
            "CREATE REL TABLE IMPLEMENTS(FROM Class TO Class);",
            "CREATE REL TABLE DECORATED_WITH(FROM Function TO Decorator);",
            "CREATE REL TABLE CLASS_DECORATED_WITH(FROM Class TO Decorator);"
        ]
        for stmt in tables_to_create:
            try:
                self.conn.execute(stmt)
            except Exception:
                pass

    def reset_database(self, new_path: str = ""):
        """Re-initializes DB connection (and switches path when new_path is provided)."""
        if new_path:
            self.db_path = ":memory:" if new_path == ":memory:" else os.path.abspath(new_path)
        self._init_db()

    def clear_data(self):
        """Removes existing nodes and edges before a full re-index so deleted entities do not linger."""
        try:
            self.conn.execute("MATCH (n) DETACH DELETE n")
        except Exception:
            pass

    def _execute_batch(
        self,
        batch_cypher: str,
        rows: List[Dict[str, Any]],
        fallback_cypher: Optional[str] = None,
    ) -> None:
        if not rows:
            return
        for start in range(0, len(rows), _INGEST_BATCH_SIZE):
            chunk = rows[start:start + _INGEST_BATCH_SIZE]
            try:
                self.conn.execute(batch_cypher, {"rows": chunk})
            except Exception:
                if fallback_cypher:
                    for row in chunk:
                        try:
                            self.conn.execute(fallback_cypher, row)
                        except Exception:
                            pass

    def ingest_parse_data(self, parse_data: Dict[str, List[Dict[str, Any]]]):
        """
        Pre-wires and deduplicates AST nodes & edges deterministically in memory, then bulk-ingests
        into LadybugDB via batched UNWIND statements (preserving 100% identical graph structure).
        """
        is_empty_db = False
        try:
            rc = self.conn.execute("MATCH (n) RETURN count(n)")
            if rc.has_next() and int(rc.get_next()[0]) == 0:
                is_empty_db = True
        except Exception:
            is_empty_db = False

        # Build in-memory lookup maps for instant PK resolution (preserving exact last-write-wins order)
        func_map: Dict[str, str] = {}
        for f in parse_data.get("functions", []):
            fid = str(f.get("id", "")).strip()
            if fid:
                func_map[f["name"]] = fid
                if "qualified_name" in f and f["qualified_name"]:
                    func_map[f["qualified_name"]] = fid

        class_map: Dict[str, str] = {
            c["name"]: str(c["id"]).strip()
            for c in parse_data.get("classes", [])
            if str(c.get("id", "")).strip()
        }

        # 1. Deduplicate Nodes (first-seen wins, matching MERGE ... ON CREATE SET)
        seen_files = set()
        file_rows: List[Dict[str, Any]] = []
        for f in parse_data.get("files", []):
            fid = str(f.get("id", "")).strip()
            if not fid or fid in seen_files:
                continue
            seen_files.add(fid)
            file_rows.append({
                "id": fid,
                "path": str(f.get("path", "")),
                "language": str(f.get("language", "unknown")),
            })

        seen_classes = set()
        class_rows: List[Dict[str, Any]] = []
        for cls in parse_data.get("classes", []):
            cid = str(cls.get("id", "")).strip()
            if not cid or cid in seen_classes:
                continue
            seen_classes.add(cid)
            class_rows.append({
                "id": cid,
                "name": str(cls.get("name", "")),
                "file_path": str(cls.get("file_path", "")),
                "category": str(cls.get("category", "class")),
            })

        seen_funcs = set()
        func_rows: List[Dict[str, Any]] = []
        for func in parse_data.get("functions", []):
            fid = str(func.get("id", "")).strip()
            if not fid or fid in seen_funcs:
                continue
            seen_funcs.add(fid)
            fname = str(func.get("name", ""))
            func_rows.append({
                "id": fid,
                "name": fname,
                "qualified_name": str(func.get("qualified_name", fname) or fname),
                "file_path": str(func.get("file_path", "")),
                "start_line": int(func.get("start_line", 1)),
                "category": str(func.get("category", "function")),
            })

        seen_decs = set()
        dec_rows: List[Dict[str, Any]] = []
        for dec in parse_data.get("decorators", []):
            did = str(dec.get("id", "")).strip()
            if not did or did in seen_decs:
                continue
            seen_decs.add(did)
            dec_rows.append({
                "id": did,
                "name": str(dec.get("name", "")),
                "target_id": str(dec.get("target_id", "")),
                "file_path": str(dec.get("file_path", "")),
            })

        # 2. Pre-resolve and deduplicate Edges in deterministic order
        seen_contains = set()
        contains_rows: List[Dict[str, str]] = []
        for rel in parse_data.get("contains", []):
            cid = str(rel.get("class_id", "")).strip()
            fid = str(rel.get("function_id", "")).strip()
            if not cid or not fid or (cid, fid) in seen_contains:
                continue
            if is_empty_db and (cid not in seen_classes or fid not in seen_funcs):
                continue
            seen_contains.add((cid, fid))
            contains_rows.append({"u": cid, "v": fid})

        seen_calls_fn = set()
        calls_fn_rows: List[Dict[str, str]] = []
        seen_calls_cls = set()
        calls_cls_rows: List[Dict[str, str]] = []
        for call in parse_data.get("calls", []):
            caller_id = str(call.get("caller_id", "")).strip()
            callee_name = str(call.get("callee_name", "")).strip()
            if not caller_id or not callee_name:
                continue
            if is_empty_db and caller_id not in seen_funcs:
                continue

            target_func_id = func_map.get(callee_name)
            target_class_id = class_map.get(callee_name)

            if target_func_id:
                if (caller_id, target_func_id) not in seen_calls_fn:
                    seen_calls_fn.add((caller_id, target_func_id))
                    calls_fn_rows.append({"u": caller_id, "v": target_func_id})
            elif target_class_id:
                if (caller_id, target_class_id) not in seen_calls_cls:
                    seen_calls_cls.add((caller_id, target_class_id))
                    calls_cls_rows.append({"u": caller_id, "v": target_class_id})

        seen_renders = set()
        renders_rows: List[Dict[str, str]] = []
        for ren in parse_data.get("renders", []):
            parent_id = str(ren.get("parent_func_id", "")).strip()
            rendered_comp = str(ren.get("rendered_component_name", "")).strip()
            if not parent_id or not rendered_comp:
                continue
            if is_empty_db and parent_id not in seen_funcs:
                continue
            target_func_id = func_map.get(rendered_comp)
            if target_func_id and (parent_id, target_func_id) not in seen_renders:
                seen_renders.add((parent_id, target_func_id))
                renders_rows.append({"u": parent_id, "v": target_func_id})

        seen_inj_c2c = set()
        inj_c2c_rows: List[Dict[str, str]] = []
        seen_inj_f2c = set()
        inj_f2c_rows: List[Dict[str, str]] = []
        seen_inj_f2f = set()
        inj_f2f_rows: List[Dict[str, str]] = []
        for inj in parse_data.get("injects", []):
            inj_id = str(inj.get("injector_id", "")).strip()
            target_name = str(inj.get("target_class_name", "")).strip()
            if not inj_id or not target_name:
                continue

            target_class_id = class_map.get(target_name)
            target_func_id = func_map.get(target_name)

            if target_class_id:
                if (not is_empty_db or inj_id in seen_classes) and (inj_id, target_class_id) not in seen_inj_c2c:
                    seen_inj_c2c.add((inj_id, target_class_id))
                    inj_c2c_rows.append({"u": inj_id, "v": target_class_id})
                if (not is_empty_db or inj_id in seen_funcs) and (inj_id, target_class_id) not in seen_inj_f2c:
                    seen_inj_f2c.add((inj_id, target_class_id))
                    inj_f2c_rows.append({"u": inj_id, "v": target_class_id})
            elif target_func_id:
                if (not is_empty_db or inj_id in seen_funcs) and (inj_id, target_func_id) not in seen_inj_f2f:
                    seen_inj_f2f.add((inj_id, target_func_id))
                    inj_f2f_rows.append({"u": inj_id, "v": target_func_id})

        seen_impl = set()
        impl_rows: List[Dict[str, str]] = []
        for imp in parse_data.get("implements", []):
            cid = str(imp.get("class_id", "")).strip()
            iface_name = str(imp.get("interface_name", "")).strip()
            if not cid or not iface_name:
                continue
            if is_empty_db and cid not in seen_classes:
                continue
            target_iface_id = class_map.get(iface_name)
            if target_iface_id and (cid, target_iface_id) not in seen_impl:
                seen_impl.add((cid, target_iface_id))
                impl_rows.append({"u": cid, "v": target_iface_id})

        # 3. Bulk Ingest Nodes & Edges via Batched UNWIND
        if is_empty_db:
            self._execute_batch(
                "UNWIND $rows AS r CREATE (fl:File {id: r.id, path: r.path, language: r.language})",
                file_rows,
                "MERGE (fl:File {id: $id}) ON CREATE SET fl.path = $path, fl.language = $language",
            )
            self._execute_batch(
                "UNWIND $rows AS r CREATE (c:Class {id: r.id, name: r.name, file_path: r.file_path, category: r.category})",
                class_rows,
                "MERGE (c:Class {id: $id}) ON CREATE SET c.name = $name, c.file_path = $file_path, c.category = $category",
            )
            self._execute_batch(
                "UNWIND $rows AS r CREATE (f:Function {id: r.id, name: r.name, qualified_name: r.qualified_name, file_path: r.file_path, start_line: r.start_line, category: r.category})",
                func_rows,
                "MERGE (f:Function {id: $id}) ON CREATE SET f.name = $name, f.qualified_name = $qualified_name, f.file_path = $file_path, f.start_line = $start_line, f.category = $category",
            )
            self._execute_batch(
                "UNWIND $rows AS r CREATE (d:Decorator {id: r.id, name: r.name, target_id: r.target_id, file_path: r.file_path})",
                dec_rows,
                "MERGE (d:Decorator {id: $id, name: $name, target_id: $target_id, file_path: $file_path})",
            )
            edge_op = "CREATE"
        else:
            self._execute_batch(
                "UNWIND $rows AS r MERGE (fl:File {id: r.id}) ON CREATE SET fl.path = r.path, fl.language = r.language",
                file_rows,
                "MERGE (fl:File {id: $id}) ON CREATE SET fl.path = $path, fl.language = $language",
            )
            self._execute_batch(
                "UNWIND $rows AS r MERGE (c:Class {id: r.id}) ON CREATE SET c.name = r.name, c.file_path = r.file_path, c.category = r.category",
                class_rows,
                "MERGE (c:Class {id: $id}) ON CREATE SET c.name = $name, c.file_path = $file_path, c.category = $category",
            )
            self._execute_batch(
                "UNWIND $rows AS r MERGE (f:Function {id: r.id}) ON CREATE SET f.name = r.name, f.qualified_name = r.qualified_name, f.file_path = r.file_path, f.start_line = r.start_line, f.category = r.category",
                func_rows,
                "MERGE (f:Function {id: $id}) ON CREATE SET f.name = $name, f.qualified_name = $qualified_name, f.file_path = $file_path, f.start_line = $start_line, f.category = $category",
            )
            self._execute_batch(
                "UNWIND $rows AS r MERGE (d:Decorator {id: r.id}) ON CREATE SET d.name = r.name, d.target_id = r.target_id, d.file_path = r.file_path",
                dec_rows,
                "MERGE (d:Decorator {id: $id, name: $name, target_id: $target_id, file_path: $file_path})",
            )
            edge_op = "MERGE"

        self._execute_batch(
            f"UNWIND $rows AS r MATCH (c:Class {{id: r.u}}), (f:Function {{id: r.v}}) {edge_op} (c)-[:CONTAINS]->(f)",
            contains_rows,
            "MATCH (c:Class {id: $u}), (f:Function {id: $v}) MERGE (c)-[:CONTAINS]->(f)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (caller:Function {{id: r.u}}), (callee:Function {{id: r.v}}) {edge_op} (caller)-[:CALLS]->(callee)",
            calls_fn_rows,
            "MATCH (caller:Function {id: $u}), (callee:Function {id: $v}) MERGE (caller)-[:CALLS]->(callee)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (caller:Function {{id: r.u}}), (callee:Class {{id: r.v}}) {edge_op} (caller)-[:CALLS]->(callee)",
            calls_cls_rows,
            "MATCH (caller:Function {id: $u}), (callee:Class {id: $v}) MERGE (caller)-[:CALLS]->(callee)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (parent:Function {{id: r.u}}), (child:Function {{id: r.v}}) {edge_op} (parent)-[:RENDERS]->(child)",
            renders_rows,
            "MATCH (parent:Function {id: $u}), (child:Function {id: $v}) MERGE (parent)-[:RENDERS]->(child)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (inj:Class {{id: r.u}}), (target:Class {{id: r.v}}) {edge_op} (inj)-[:INJECTS]->(target)",
            inj_c2c_rows,
            "MATCH (inj:Class {id: $u}), (target:Class {id: $v}) MERGE (inj)-[:INJECTS]->(target)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (inj:Function {{id: r.u}}), (target:Class {{id: r.v}}) {edge_op} (inj)-[:INJECTS]->(target)",
            inj_f2c_rows,
            "MATCH (inj:Function {id: $u}), (target:Class {id: $v}) MERGE (inj)-[:INJECTS]->(target)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (inj:Function {{id: r.u}}), (target:Function {{id: r.v}}) {edge_op} (inj)-[:INJECTS]->(target)",
            inj_f2f_rows,
            "MATCH (inj:Function {id: $u}), (target:Function {id: $v}) MERGE (inj)-[:INJECTS]->(target)",
        )
        self._execute_batch(
            f"UNWIND $rows AS r MATCH (c:Class {{id: r.u}}), (iface:Class {{id: r.v}}) {edge_op} (c)-[:IMPLEMENTS]->(iface)",
            impl_rows,
            "MATCH (c:Class {id: $u}), (iface:Class {id: $v}) MERGE (c)-[:IMPLEMENTS]->(iface)",
        )

    @staticmethod
    def _build_caller_queries(symbol_name: str, depth: int) -> List[Tuple[str, Dict[str, Any]]]:
        depth = max(1, min(depth, 10))
        query_func = f"""
        MATCH (target:Function)<-[:CALLS|RENDERS*1..{depth}]-(caller:Function)
        WHERE target.name = $name OR target.id = $name OR target.qualified_name = $name
        RETURN DISTINCT caller.id AS id, caller.name AS name, caller.file_path AS file_path, caller.start_line AS start_line, caller.category AS category
        ORDER BY id
        """
        query_cls = f"""
        MATCH (target:Class)<-[:CALLS*1..{depth}]-(caller:Function)
        WHERE target.name = $name OR target.id = $name
        RETURN DISTINCT caller.id AS id, caller.name AS name, caller.file_path AS file_path, caller.start_line AS start_line, caller.category AS category
        ORDER BY id
        """
        return [(query_func, {"name": symbol_name}), (query_cls, {"name": symbol_name})]

    @staticmethod
    def _build_injection_queries(class_name: str) -> List[Tuple[str, Dict[str, Any]]]:
        q1 = """
        MATCH (injector:Class)-[:INJECTS]->(target:Class)
        WHERE target.name = $name OR target.id = $name
        RETURN DISTINCT injector.id AS id, injector.name AS name, injector.file_path AS file_path, injector.category AS category
        ORDER BY id
        """
        q2 = """
        MATCH (injector:Function)-[:INJECTS]->(target:Function)
        WHERE target.name = $name OR target.id = $name
        RETURN DISTINCT injector.id AS id, injector.name AS name, injector.file_path AS file_path, injector.category AS category
        ORDER BY id
        """
        return [(q1, {"name": class_name}), (q2, {"name": class_name})]

    @staticmethod
    def _merge_caller_rows(row_groups: List[List[Any]]) -> List[Dict[str, Any]]:
        seen_ids = set()
        results_list: List[Dict[str, Any]] = []
        for rows in row_groups:
            for row in rows:
                cid = row[0]
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    results_list.append({
                        "id": cid,
                        "name": row[1],
                        "file_path": row[2],
                        "start_line": row[3],
                        "category": row[4],
                    })
        return results_list

    @staticmethod
    def _merge_injection_rows(row_groups: List[List[Any]]) -> List[Dict[str, Any]]:
        seen_ids = set()
        results_list: List[Dict[str, Any]] = []
        for rows in row_groups:
            for row in rows:
                iid = row[0]
                if iid not in seen_ids:
                    seen_ids.add(iid)
                    results_list.append({
                        "id": iid,
                        "name": row[1],
                        "file_path": row[2],
                        "category": row[3],
                    })
        return results_list

    def consult_symbol(self, symbol_name: str, depth: int = 3) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Executes caller blast-radius and DI injection queries concurrently in a single 4-way parallel wave,
        returning deterministic (callers, injections) lists.
        """
        caller_qs = self._build_caller_queries(symbol_name, depth)
        inj_qs = self._build_injection_queries(symbol_name)
        all_rows = self._execute_parallel_reads(caller_qs + inj_qs)
        callers = self._merge_caller_rows(all_rows[:2])
        injections = self._merge_injection_rows(all_rows[2:])
        return callers, injections

    def get_blast_radius(self, function_name: str, depth: int = 3) -> List[Dict[str, Any]]:
        """
        Finds all functions/components/queries that directly or indirectly depend on function_name or table_name
        up to `depth` levels deep across CALLS and RENDERS relationships.
        """
        row_groups = self._execute_parallel_reads(self._build_caller_queries(function_name, depth))
        return self._merge_caller_rows(row_groups)

    def get_injection_dependencies(self, class_name: str) -> List[Dict[str, Any]]:
        """
        Finds classes or functions (Controllers/Services/Tables/Packages) that inject or reference class_name.
        """
        row_groups = self._execute_parallel_reads(self._build_injection_queries(class_name))
        return self._merge_injection_rows(row_groups)

    def export_graph_data(self) -> Dict[str, Any]:
        """
        Exports all nodes, edges, and summary metadata from the graph database as a dictionary.
        Includes Classes, Functions, CALLS, INJECTS, CONTAINS, RENDERS, IMPLEMENTS,
        and dataset-to-column links for CSV schemas.
        """
        nodes: List[Dict[str, Any]] = []
        node_ids = set()
        dataset_ids = set()
        csv_columns: List[tuple] = []

        # 0. Count indexed files & languages
        files_count = 0
        languages: Dict[str, int] = {}
        try:
            rf = self.conn.execute("MATCH (fl:File) RETURN fl.id, fl.language")
            while rf.has_next():
                row = rf.get_next()
                files_count += 1
                lang = str(row[1] or "unknown")
                languages[lang] = languages.get(lang, 0) + 1
        except Exception:
            pass

        # 1. Fetch Classes
        r = self.conn.execute("MATCH (c:Class) RETURN c.id, c.name, c.file_path, c.category")
        while r.has_next():
            row = r.get_next()
            nid = str(row[0])
            name = str(row[1])
            file_path = str(row[2])
            cat = str(row[3]) or "class"

            group = "class"
            lname = name.lower()
            lcat = cat.lower()
            if "controller" in lname or "controller" in lcat:
                group = "controller"
            elif "service" in lname or "service" in lcat:
                group = "service"
            elif "module" in lname or "module" in lcat or lcat in ("package", "npm_dependency"):
                group = "module"
            elif (
                "schema" in lname
                or "entity" in lname
                or "dto" in lname
                or lcat in ("table", "dataset", "csv_column", "config_key")
                or "model" in lname
            ):
                group = "schema"
            elif lcat in ("document", "pdf_document"):
                group = "document"

            if lcat == "dataset":
                dataset_ids.add(nid)
            elif lcat == "csv_column":
                csv_columns.append((nid, file_path))

            nodes.append({
                "id": nid,
                "label": name,
                "group": group,
                "category": cat,
                "file_path": file_path,
                "start_line": 1,
                "node_type": "Class",
                "shape": "box"
            })
            node_ids.add(nid)

        # 2. Fetch Functions
        r = self.conn.execute("MATCH (f:Function) RETURN f.id, f.name, f.qualified_name, f.file_path, f.start_line, f.category")
        while r.has_next():
            row = r.get_next()
            nid = str(row[0])
            name = str(row[1])
            qname = str(row[2])
            file_path = str(row[3])
            start_line = row[4]
            cat = str(row[5]) or "function"
            lcat = cat.lower()

            group = "function"
            if cat == "component" or "component" in lcat:
                group = "component"
            elif cat == "endpoint" or "endpoint" in lcat:
                group = "endpoint"
            elif cat == "method" or "method" in lcat:
                group = "method"
            elif lcat in ("query", "procedure"):
                group = "query"
            elif lcat in ("section", "pdf_page"):
                group = "document"

            nodes.append({
                "id": nid,
                "label": name,
                "group": group,
                "category": cat,
                "file_path": file_path,
                "start_line": start_line,
                "node_type": "Function",
                "qualified_name": qname,
                "shape": "ellipse" if group in ["function", "method", "query"] else "box"
            })
            node_ids.add(nid)

        edges: List[Dict[str, Any]] = []
        edge_set = set()
        node_degree = {nid: 0 for nid in node_ids}

        def add_edge(u: str, v: str, rel_type: str, label: str, weight: int = 1, dashes: bool = False):
            if u in node_ids and v in node_ids:
                k = (u, v, rel_type)
                if k not in edge_set:
                    edge_set.add(k)
                    edge_obj: Dict[str, Any] = {
                        "from": u,
                        "to": v,
                        "type": rel_type,
                        "label": label,
                        "arrows": "to",
                    }
                    if dashes:
                        edge_obj["dashes"] = True
                    edges.append(edge_obj)
                    node_degree[u] = node_degree.get(u, 0) + weight
                    node_degree[v] = node_degree.get(v, 0) + weight

        # CALLS
        r = self.conn.execute("MATCH (a)-[r:CALLS]->(b) RETURN a.id, b.id")
        while r.has_next():
            row = r.get_next()
            add_edge(str(row[0]), str(row[1]), "CALLS", "calls", weight=1)

        # INJECTS
        r = self.conn.execute("MATCH (a)-[r:INJECTS]->(b) RETURN a.id, b.id")
        while r.has_next():
            row = r.get_next()
            add_edge(str(row[0]), str(row[1]), "INJECTS", "injects", weight=2, dashes=True)

        # CONTAINS
        r = self.conn.execute("MATCH (c:Class)-[r:CONTAINS]->(f:Function) RETURN c.id, f.id")
        while r.has_next():
            row = r.get_next()
            add_edge(str(row[0]), str(row[1]), "CONTAINS", "contains", weight=1)

        # RENDERS (React JSX hierarchy)
        try:
            r = self.conn.execute("MATCH (a:Function)-[r:RENDERS]->(b:Function) RETURN a.id, b.id")
            while r.has_next():
                row = r.get_next()
                add_edge(str(row[0]), str(row[1]), "RENDERS", "renders", weight=2)
        except Exception:
            pass

        # IMPLEMENTS (Class -> Interface)
        try:
            r = self.conn.execute("MATCH (a:Class)-[r:IMPLEMENTS]->(b:Class) RETURN a.id, b.id")
            while r.has_next():
                row = r.get_next()
                add_edge(str(row[0]), str(row[1]), "IMPLEMENTS", "implements", weight=1, dashes=True)
        except Exception:
            pass

        # Link CSV columns back to their parent dataset node
        for col_id, _ in csv_columns:
            parent_prefix = col_id.rsplit("::", 1)[0]
            if parent_prefix in dataset_ids:
                add_edge(parent_prefix, col_id, "CONTAINS", "contains", weight=1)

        for n in nodes:
            n["degree"] = node_degree.get(n["id"], 0)

        random.shuffle(nodes)

        return {
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "files": files_count,
                "nodes": len(nodes),
                "edges": len(edges),
                "languages": languages,
            },
        }

    def export_graph_html(self, output_file: str = "grafeando-graph.html") -> str:
        """
        Exports the entire graph database into a standalone interactive HTML visualizer
        with physics simulation, multi-select category filters, random 300-node default limit
        with Show More pagination, instant search, and node neighborhood / blast radius inspector.
        """
        graph_data = self.export_graph_data()
        nodes = graph_data["nodes"]
        edges = graph_data["edges"]

        nodes_json = json.dumps(nodes)
        edges_json = json.dumps(edges)

        html_template = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Grafeando Graph Explorer</title>
  <script src="https://unpkg.com/vis-network/standalone/umd/vis-network.min.js"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;700&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg-primary: #090d16;
      --bg-secondary: #0f172a;
      --bg-glass: rgba(15, 23, 42, 0.88);
      --border-color: rgba(255, 255, 255, 0.09);
      --border-focus: rgba(56, 189, 248, 0.4);
      --text-primary: #f8fafc;
      --text-secondary: #94a3b8;
      --text-muted: #64748b;
      --accent-cyan: #38bdf8;
      --accent-purple: #a855f7;
      --accent-emerald: #10b981;
      --accent-amber: #f59e0b;
      --accent-rose: #f43f5e;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
      background: radial-gradient(circle at 50% 0%, #1e1b4b 0%, #090d16 60%);
      color: var(--text-primary);
      overflow: hidden;
      width: 100vw;
      height: 100vh;
      display: flex;
    }}
    #network-container {{
      flex: 1;
      height: 100vh;
      position: relative;
      background: radial-gradient(#1e293b 1px, transparent 1px);
      background-size: 32px 32px;
    }}
    .top-toolbar {{
      position: absolute;
      top: 16px;
      left: 16px;
      right: 16px;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      z-index: 50;
      pointer-events: none;
      flex-wrap: wrap;
    }}
    .toolbar-card {{
      pointer-events: auto;
      background: var(--bg-glass);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      border: 1px solid var(--border-color);
      border-radius: 14px;
      padding: 8px 14px;
      box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.5), 0 8px 10px -6px rgba(0, 0, 0, 0.4);
      display: flex;
      align-items: center;
      gap: 10px;
    }}
    .logo-badge {{
      display: flex;
      align-items: center;
      gap: 8px;
      font-weight: 800;
      font-size: 15px;
      color: #fff;
      letter-spacing: -0.3px;
    }}
    .logo-icon {{ font-size: 18px; color: var(--accent-cyan); }}
    .stats-pill {{
      font-size: 12px;
      font-weight: 600;
      color: var(--text-secondary);
      background: rgba(255, 255, 255, 0.05);
      padding: 5px 10px;
      border-radius: 8px;
      border: 1px solid var(--border-color);
      display: flex;
      align-items: center;
      gap: 6px;
    }}
    .stats-count {{ color: var(--accent-cyan); }}
    .limit-control {{
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: var(--text-secondary);
      font-weight: 600;
    }}
    .limit-select {{
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid var(--border-color);
      color: var(--text-primary);
      padding: 5px 10px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      font-family: inherit;
      outline: none;
      cursor: pointer;
      transition: all 0.2s;
    }}
    .limit-select:focus {{
      border-color: var(--accent-cyan);
      background: rgba(255, 255, 255, 0.1);
    }}
    .limit-select option {{
      background: var(--bg-secondary);
      color: var(--text-primary);
    }}
    .search-wrapper {{ position: relative; width: 260px; }}
    .search-input {{
      width: 100%;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid var(--border-color);
      border-radius: 10px;
      padding: 7px 12px 7px 32px;
      font-size: 13px;
      color: var(--text-primary);
      font-family: inherit;
      outline: none;
      transition: all 0.2s ease;
    }}
    .search-input:focus {{
      background: rgba(255, 255, 255, 0.1);
      border-color: var(--accent-cyan);
      box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.2);
    }}
    .search-icon {{
      position: absolute;
      left: 10px;
      top: 50%;
      transform: translateY(-50%);
      font-size: 12px;
      color: var(--text-muted);
    }}
    .autocomplete-list {{
      position: absolute;
      top: calc(100% + 6px);
      left: 0;
      right: 0;
      background: var(--bg-secondary);
      border: 1px solid var(--border-color);
      border-radius: 10px;
      max-height: 280px;
      overflow-y: auto;
      z-index: 100;
      display: none;
      box-shadow: 0 12px 28px rgba(0,0,0,0.6);
    }}
    .autocomplete-item {{
      padding: 8px 12px;
      font-size: 12px;
      cursor: pointer;
      display: flex;
      justify-content: space-between;
      align-items: center;
      border-bottom: 1px solid rgba(255,255,255,0.03);
    }}
    .autocomplete-item:hover {{
      background: rgba(56, 189, 248, 0.15);
      color: var(--accent-cyan);
    }}
    .btn {{
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid var(--border-color);
      color: var(--text-primary);
      padding: 6px 12px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 6px;
      transition: all 0.2s;
      outline: none;
      font-family: inherit;
    }}
    .btn:hover {{
      background: rgba(255, 255, 255, 0.12);
      border-color: rgba(255, 255, 255, 0.2);
    }}
    .btn-active {{
      background: rgba(56, 189, 248, 0.2);
      border-color: var(--accent-cyan);
      color: var(--accent-cyan);
    }}
    .filter-panel {{
      position: absolute;
      bottom: 20px;
      left: 20px;
      background: var(--bg-glass);
      backdrop-filter: blur(16px);
      border: 1px solid var(--border-color);
      border-radius: 14px;
      padding: 10px 14px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      z-index: 40;
      max-width: 65%;
      box-shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.5);
    }}
    .filter-header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 11px;
      font-weight: 700;
      color: var(--text-muted);
      text-transform: uppercase;
      letter-spacing: 0.5px;
    }}
    .filter-actions {{ display: flex; gap: 8px; }}
    .filter-action-link {{
      color: var(--accent-cyan);
      cursor: pointer;
      text-transform: none;
      font-size: 11px;
      font-weight: 600;
      transition: opacity 0.15s;
    }}
    .filter-action-link:hover {{ text-decoration: underline; }}
    .filter-pills {{ display: flex; flex-wrap: wrap; gap: 6px; }}
    .pill {{
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid var(--border-color);
      padding: 5px 10px;
      border-radius: 8px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 6px;
      transition: all 0.15s;
      user-select: none;
      color: var(--text-muted);
    }}
    .pill:hover {{ background: rgba(255, 255, 255, 0.08); color: var(--text-primary); }}
    .pill.active {{
      color: var(--text-primary);
      border-color: rgba(255, 255, 255, 0.25);
      box-shadow: 0 0 10px rgba(0,0,0,0.3);
    }}
    .pill-checkbox {{
      width: 13px;
      height: 13px;
      border-radius: 3px;
      border: 1.5px solid var(--text-muted);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 9px;
      color: #000;
      background: transparent;
      transition: all 0.15s;
    }}
    .pill.active .pill-checkbox {{ background: #fff; border-color: #fff; }}
    .dot {{ width: 7px; height: 7px; border-radius: 50%; }}
    .edge-toolbar {{ position: absolute; bottom: 20px; right: 20px; display: flex; gap: 8px; z-index: 40; }}
    .inspector-drawer {{
      position: absolute;
      top: 0;
      right: 0;
      bottom: 0;
      width: 380px;
      background: rgba(10, 15, 29, 0.95);
      backdrop-filter: blur(24px);
      border-left: 1px solid var(--border-color);
      box-shadow: -10px 0 30px rgba(0, 0, 0, 0.7);
      z-index: 80;
      transform: translateX(100%);
      transition: transform 0.3s cubic-bezier(0.16, 1, 0.3, 1);
      display: flex;
      flex-direction: column;
    }}
    .inspector-drawer.open {{ transform: translateX(0); }}
    .inspector-header {{
      padding: 20px;
      border-bottom: 1px solid var(--border-color);
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
    }}
    .inspector-title {{ font-size: 16px; font-weight: 700; word-break: break-all; color: #fff; }}
    .badge {{
      display: inline-block;
      margin-top: 6px;
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      padding: 3px 8px;
      border-radius: 6px;
    }}
    .close-btn {{
      background: none;
      border: none;
      color: var(--text-muted);
      font-size: 18px;
      cursor: pointer;
      padding: 4px;
      border-radius: 6px;
    }}
    .close-btn:hover {{ color: #fff; background: rgba(255,255,255,0.1); }}
    .inspector-body {{
      padding: 20px;
      overflow-y: auto;
      flex: 1;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }}
    .meta-box {{
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid var(--border-color);
      border-radius: 10px;
      padding: 12px;
      font-size: 12px;
      font-family: 'JetBrains Mono', monospace;
      color: var(--text-secondary);
      word-break: break-all;
    }}
    .meta-label {{
      font-size: 10px;
      font-weight: 700;
      color: var(--text-muted);
      text-transform: uppercase;
      letter-spacing: 0.5px;
      margin-bottom: 4px;
      font-family: 'Plus Jakarta Sans', sans-serif;
    }}
    .rel-section-title {{
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--text-muted);
      margin-bottom: 8px;
      display: flex;
      justify-content: space-between;
    }}
    .rel-list {{ display: flex; flex-direction: column; gap: 6px; max-height: 180px; overflow-y: auto; }}
    .rel-item {{
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid var(--border-color);
      padding: 8px 10px;
      border-radius: 8px;
      font-size: 12px;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: space-between;
      transition: all 0.15s;
    }}
    .rel-item:hover {{
      background: rgba(56, 189, 248, 0.12);
      border-color: rgba(56, 189, 248, 0.3);
      color: var(--accent-cyan);
    }}
    .rel-tag {{
      font-size: 9px;
      padding: 2px 6px;
      border-radius: 4px;
      background: rgba(255,255,255,0.08);
      color: var(--text-muted);
    }}
    .blast-radius-btn {{
      background: linear-gradient(135deg, #6366f1 0%, #a855f7 100%);
      color: #fff;
      border: none;
      padding: 10px;
      border-radius: 10px;
      font-weight: 700;
      font-size: 12px;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      margin-top: 4px;
      transition: opacity 0.2s;
    }}
    .blast-radius-btn:hover {{ opacity: 0.9; }}
  </style>
</head>
<body>
  <div id="network-container"></div>
  <div class="top-toolbar">
    <div class="toolbar-card">
      <div class="logo-badge">
        <span class="logo-icon">🕸️</span>
        <span>Grafeando Explorer</span>
      </div>
      <div class="stats-pill" id="stats-display">
        <span>Showing</span> <span class="stats-count" id="stat-visible-nodes">0</span> <span>/</span> <span id="stat-total-nodes">0</span> <span>nodes</span>
      </div>
    </div>
    <div class="toolbar-card">
      <div class="limit-control">
        <span>Max Nodes:</span>
        <select class="limit-select" id="limit-select">
          <option value="300" selected>300 nodes (Default)</option>
          <option value="600">600 nodes</option>
          <option value="1000">1,000 nodes</option>
          <option value="2500">2,500 nodes</option>
          <option value="5000">5,000 nodes</option>
          <option value="999999">All / Unlimited</option>
        </select>
        <button class="btn" id="btn-show-more" title="Show 300 more random nodes">➕ Show More (+300)</button>
      </div>
      <div class="search-wrapper">
        <span class="search-icon">🔍</span>
        <input type="text" class="search-input" id="search-input" placeholder="Search symbol or path..." autocomplete="off" />
        <div class="autocomplete-list" id="autocomplete-list"></div>
      </div>
      <button class="btn" id="btn-focus-mode" title="Highlight neighbors of selected node">🎯 Focus Neighbors</button>
      <button class="btn" id="btn-physics" title="Toggle force layout simulation">⚡ Physics</button>
      <button class="btn" id="btn-fit" title="Fit all nodes in view">🔍 Reset Zoom</button>
    </div>
  </div>
  <div class="filter-panel">
    <div class="filter-header">
      <span>Category Filters (Multi-Select)</span>
      <div class="filter-actions">
        <span class="filter-action-link" id="select-all-cats">Select All</span>
        <span style="color:var(--border-color)">|</span>
        <span class="filter-action-link" id="clear-all-cats">Clear All</span>
      </div>
    </div>
    <div class="filter-pills" id="filter-pills"></div>
  </div>
  <div class="edge-toolbar">
    <div class="toolbar-card">
      <button class="btn btn-active" id="toggle-calls" data-type="CALLS">📞 Calls</button>
      <button class="btn btn-active" id="toggle-injects" data-type="INJECTS">💉 Injects</button>
      <button class="btn btn-active" id="toggle-renders" data-type="RENDERS">⚛️ Renders</button>
      <button class="btn btn-active" id="toggle-contains" data-type="CONTAINS">📦 Contains</button>
    </div>
  </div>
  <div class="inspector-drawer" id="inspector-drawer">
    <div class="inspector-header">
      <div>
        <div class="inspector-title" id="inspect-name">Node Name</div>
        <span class="badge" id="inspect-badge">CLASS</span>
      </div>
      <button class="close-btn" id="inspect-close">✕</button>
    </div>
    <div class="inspector-body">
      <div>
        <div class="meta-label">File Location</div>
        <div class="meta-box" id="inspect-file">src/example.ts:1</div>
      </div>
      <button class="blast-radius-btn" id="btn-calc-blast">
        <span>💥</span> Focus Blast Radius (3 Hops)
      </button>
      <div>
        <div class="rel-section-title">
          <span>Incoming Dependents (Callers / Injectors)</span>
          <span id="count-incoming" class="rel-tag">0</span>
        </div>
        <div class="rel-list" id="list-incoming"></div>
      </div>
      <div>
        <div class="rel-section-title">
          <span>Outgoing Dependencies (Callees / Injected)</span>
          <span id="count-outgoing" class="rel-tag">0</span>
        </div>
        <div class="rel-list" id="list-outgoing"></div>
      </div>
    </div>
  </div>
  <script>
    const rawNodes = {nodes_json};
    const rawEdges = {edges_json};

    function shuffleArray(arr) {{
      for (let i = arr.length - 1; i > 0; i--) {{
        const j = Math.floor(Math.random() * (i + 1));
        [arr[i], arr[j]] = [arr[j], arr[i]];
      }}
    }}
    shuffleArray(rawNodes);

    const colorMap = {{
      controller: {{ bg: '#8b5cf6', border: '#a78bfa', text: '#ffffff' }},
      service:    {{ bg: '#0284c7', border: '#38bdf8', text: '#ffffff' }},
      module:     {{ bg: '#059669', border: '#34d399', text: '#ffffff' }},
      schema:     {{ bg: '#d97706', border: '#fbbf24', text: '#ffffff' }},
      document:   {{ bg: '#0d9488', border: '#5eead4', text: '#ffffff' }},
      class:      {{ bg: '#475569', border: '#94a3b8', text: '#ffffff' }},
      endpoint:   {{ bg: '#4f46e5', border: '#818cf8', text: '#ffffff' }},
      component:  {{ bg: '#db2777', border: '#f472b6', text: '#ffffff' }},
      query:      {{ bg: '#ea580c', border: '#fb923c', text: '#ffffff' }},
      method:     {{ bg: '#0f766e', border: '#2dd4bf', text: '#ffffff' }},
      function:   {{ bg: '#1e293b', border: '#64748b', text: '#cbd5e1' }}
    }};

    const allCategories = new Set();
    const groupCounts = {{}};
    rawNodes.forEach(n => {{
      allCategories.add(n.group);
      groupCounts[n.group] = (groupCounts[n.group] || 0) + 1;
    }});

    let selectedCategories = new Set(allCategories);
    const NODE_PAGE_STEP = 300;
    let currentNodeLimit = NODE_PAGE_STEP;
    const edgeTypes = {{ CALLS: true, INJECTS: true, RENDERS: true, IMPLEMENTS: true, CONTAINS: true }};

    const nodesDataSet = new vis.DataSet([]);
    const edgesDataSet = new vis.DataSet([]);

    const container = document.getElementById('network-container');
    const data = {{ nodes: nodesDataSet, edges: edgesDataSet }};

    const options = {{
      nodes: {{ scaling: {{ min: 10, max: 30 }} }},
      edges: {{ smooth: {{ enabled: true, type: 'dynamic' }} }},
      physics: {{
        enabled: true,
        solver: 'forceAtlas2Based',
        forceAtlas2Based: {{
          gravitationalConstant: -35,
          centralGravity: 0.005,
          springLength: 70,
          springConstant: 0.12,
          damping: 0.4
        }},
        stabilization: {{ iterations: 90, updateInterval: 25 }}
      }},
      interaction: {{ hover: true, tooltipDelay: 100, keyboard: true }}
    }};

    const network = new vis.Network(container, data, options);

    function applyFiltersAndRender(fit = false) {{
      const filteredByCategory = rawNodes.filter(n => selectedCategories.has(n.group));
      const limitedNodes = filteredByCategory.slice(0, currentNodeLimit);
      const visibleNodeIds = new Set(limitedNodes.map(n => n.id));

      const formattedNodes = limitedNodes.map(n => {{
        const c = colorMap[n.group] || colorMap.class;
        return {{
          id: n.id,
          label: n.label,
          shape: n.shape || 'box',
          color: {{
            background: c.bg,
            border: c.border,
            highlight: {{ background: c.border, border: '#ffffff' }},
            hover: {{ background: c.border, border: '#ffffff' }}
          }},
          font: {{ color: c.text, size: 12, face: 'Plus Jakarta Sans', strokeWidth: 0 }},
          margin: {{ top: 6, bottom: 6, left: 10, right: 10 }},
          borderWidth: 1.5,
          shadow: {{ enabled: true, color: 'rgba(0,0,0,0.3)', size: 4 }},
          meta: n
        }};
      }});

      const formattedEdges = [];
      rawEdges.forEach((e, idx) => {{
        if (edgeTypes[e.type] && visibleNodeIds.has(e.from) && visibleNodeIds.has(e.to)) {{
          let col = '#475569';
          let dashes = false;
          if (e.type === 'CALLS') col = '#38bdf8';
          if (e.type === 'INJECTS') {{ col = '#a855f7'; dashes = true; }}
          if (e.type === 'RENDERS') col = '#f472b6';
          if (e.type === 'IMPLEMENTS') {{ col = '#34d399'; dashes = true; }}
          if (e.type === 'CONTAINS') col = '#334155';

          formattedEdges.push({{
            id: 'e_' + idx,
            from: e.from,
            to: e.to,
            arrows: 'to',
            dashes: dashes,
            color: {{ color: col, highlight: '#ffffff', opacity: 0.5 }},
            width: e.type === 'INJECTS' ? 2 : 1.2,
            smooth: {{ type: 'continuous' }},
            meta: e
          }});
        }}
      }});

      nodesDataSet.clear();
      nodesDataSet.add(formattedNodes);
      edgesDataSet.clear();
      edgesDataSet.add(formattedEdges);

      document.getElementById('stat-visible-nodes').innerText = formattedNodes.length.toLocaleString();
      document.getElementById('stat-total-nodes').innerText = rawNodes.length.toLocaleString();

      const btnShowMore = document.getElementById('btn-show-more');
      if (btnShowMore) {{
        const remaining = Math.max(0, filteredByCategory.length - limitedNodes.length);
        if (remaining > 0) {{
          const nextBatch = Math.min(NODE_PAGE_STEP, remaining);
          btnShowMore.disabled = false;
          btnShowMore.style.opacity = '1';
          btnShowMore.textContent = `➕ Show More (+${{nextBatch.toLocaleString()}})`;
        }} else {{
          btnShowMore.disabled = true;
          btnShowMore.style.opacity = '0.5';
          btnShowMore.textContent = 'All Shown';
        }}
      }}

      if (fit) {{
        network.fit({{ animation: {{ duration: 500, easingFunction: 'easeInOutQuad' }} }});
      }}
    }}

    const pillsContainer = document.getElementById('filter-pills');
    function renderCategoryPills() {{
      pillsContainer.innerHTML = '';
      const sortedCategories = Array.from(allCategories).sort((a,b) => (groupCounts[b] || 0) - (groupCounts[a] || 0));

      sortedCategories.forEach(cat => {{
        const isSelected = selectedCategories.has(cat);
        const c = colorMap[cat] || colorMap.class;
        const pill = document.createElement('div');
        pill.className = `pill ${{isSelected ? 'active' : ''}}`;
        if (isSelected) {{
          pill.style.background = 'rgba(255, 255, 255, 0.08)';
          pill.style.borderColor = c.border;
        }}

        pill.innerHTML = `
          <div class=\"pill-checkbox\">${{isSelected ? '✓' : ''}}</div>
          <div class=\"dot\" style=\"background:${{c.bg}}\"></div>
          <span>${{cat}}</span>
          <span style=\"opacity:0.6; font-size:10px;\">${{groupCounts[cat] || 0}}</span>
        `;

        pill.onclick = () => {{
          if (selectedCategories.has(cat)) {{
            if (selectedCategories.size > 1) {{
              selectedCategories.delete(cat);
            }}
          }} else {{
            selectedCategories.add(cat);
          }}
          renderCategoryPills();
          applyFiltersAndRender(false);
        }};

        pillsContainer.appendChild(pill);
      }});
    }}

    document.getElementById('select-all-cats').onclick = () => {{
      selectedCategories = new Set(allCategories);
      renderCategoryPills();
      applyFiltersAndRender(true);
    }};

    document.getElementById('clear-all-cats').onclick = () => {{
      selectedCategories = new Set(['controller', 'service']);
      renderCategoryPills();
      applyFiltersAndRender(true);
    }};

    const limitSelect = document.getElementById('limit-select');
    function syncLimitSelect(limitVal) {{
      const valStr = String(limitVal);
      const existing = Array.from(limitSelect.options).find(opt => opt.value === valStr);
      if (existing) {{
        limitSelect.value = valStr;
      }} else {{
        let customOpt = document.getElementById('limit-custom-option');
        if (!customOpt) {{
          customOpt = document.createElement('option');
          customOpt.id = 'limit-custom-option';
          limitSelect.insertBefore(customOpt, limitSelect.lastElementChild);
        }}
        customOpt.value = valStr;
        customOpt.textContent = `${{limitVal.toLocaleString()}} nodes`;
        limitSelect.value = valStr;
      }}
    }}

    limitSelect.addEventListener('change', (e) => {{
      currentNodeLimit = parseInt(e.target.value, 10) || NODE_PAGE_STEP;
      applyFiltersAndRender(true);
    }});

    document.getElementById('btn-show-more').addEventListener('click', () => {{
      currentNodeLimit += NODE_PAGE_STEP;
      syncLimitSelect(currentNodeLimit);
      applyFiltersAndRender(false);
    }});

    ['CALLS', 'INJECTS', 'RENDERS', 'CONTAINS'].forEach(type => {{
      const btn = document.getElementById(`toggle-${{type.toLowerCase()}}`);
      if (!btn) return;
      btn.onclick = () => {{
        edgeTypes[type] = !edgeTypes[type];
        btn.classList.toggle('btn-active', edgeTypes[type]);
        applyFiltersAndRender(false);
      }};
    }});

    let physicsEnabled = true;
    document.getElementById('btn-physics').onclick = () => {{
      physicsEnabled = !physicsEnabled;
      network.setOptions({{ physics: {{ enabled: physicsEnabled }} }});
      document.getElementById('btn-physics').classList.toggle('btn-active', physicsEnabled);
    }};

    document.getElementById('btn-fit').onclick = () => {{
      network.fit({{ animation: {{ duration: 600, easingFunction: 'easeInOutQuad' }} }});
    }};

    const searchInput = document.getElementById('search-input');
    const autoList = document.getElementById('autocomplete-list');

    searchInput.addEventListener('input', (e) => {{
      const val = e.target.value.toLowerCase().trim();
      if (!val) {{
        autoList.style.display = 'none';
        return;
      }}
      const matches = rawNodes.filter(n => n.label.toLowerCase().includes(val) || n.file_path.toLowerCase().includes(val)).slice(0, 15);
      if (matches.length === 0) {{
        autoList.style.display = 'none';
        return;
      }}
      autoList.innerHTML = matches.map(m => `
        <div class=\"autocomplete-item\" data-id=\"${{m.id}}\">
          <div>
            <strong>${{m.label}}</strong>
            <div style=\"font-size:10px; color:#64748b;\">${{m.file_path.split('/').slice(-2).join('/')}}</div>
          </div>
          <span class=\"badge\" style=\"background:${{colorMap[m.group]?.bg || '#475569'}}\">${{m.group}}</span>
        </div>
      `).join('');
      autoList.style.display = 'block';

      autoList.querySelectorAll('.autocomplete-item').forEach(item => {{
        item.onclick = () => {{
          const targetId = item.getAttribute('data-id');
          selectAndFocusNode(targetId, true);
          autoList.style.display = 'none';
          searchInput.value = '';
        }};
      }});
    }});

    document.addEventListener('click', (e) => {{
      if (!searchInput.contains(e.target) && !autoList.contains(e.target)) {{
        autoList.style.display = 'none';
      }}
    }});

    const drawer = document.getElementById('inspector-drawer');
    const inspectName = document.getElementById('inspect-name');
    const inspectBadge = document.getElementById('inspect-badge');
    const inspectFile = document.getElementById('inspect-file');
    const listIncoming = document.getElementById('list-incoming');
    const listOutgoing = document.getElementById('list-outgoing');
    const countIncoming = document.getElementById('count-incoming');
    const countOutgoing = document.getElementById('count-outgoing');
    let selectedNodeId = null;

    document.getElementById('inspect-close').onclick = () => {{
      drawer.classList.remove('open');
    }};

    window.selectAndFocusNode = function(nodeId, ensureVisible = false) {{
      selectedNodeId = nodeId;
      const nodeMeta = rawNodes.find(n => n.id === nodeId);
      if (!nodeMeta) return;

      if (ensureVisible && !nodesDataSet.get(nodeId)) {{
        if (!selectedCategories.has(nodeMeta.group)) {{
          selectedCategories.add(nodeMeta.group);
          renderCategoryPills();
        }}
        const idx = rawNodes.indexOf(nodeMeta);
        if (idx >= currentNodeLimit) {{
          rawNodes.splice(idx, 1);
          rawNodes.unshift(nodeMeta);
        }}
        applyFiltersAndRender(false);
      }}

      network.selectNodes([nodeId]);
      network.focus(nodeId, {{ scale: 1.2, animation: {{ duration: 500, easingFunction: 'easeInOutQuad' }} }});

      inspectName.innerText = nodeMeta.label;
      const c = colorMap[nodeMeta.group] || colorMap.class;
      inspectBadge.innerText = nodeMeta.group.toUpperCase();
      inspectBadge.style.background = c.bg;
      inspectFile.innerText = `${{nodeMeta.file_path}}:${{nodeMeta.start_line || 1}}`;

      const incoming = rawEdges.filter(e => e.to === nodeId);
      const outgoing = rawEdges.filter(e => e.from === nodeId);

      countIncoming.innerText = incoming.length;
      countOutgoing.innerText = outgoing.length;

      listIncoming.innerHTML = incoming.map(e => {{
        const src = rawNodes.find(n => n.id === e.from);
        const name = src ? src.label : e.from;
        return `<div class=\"rel-item\" onclick=\"selectAndFocusNode('${{e.from}}', true)\">
          <span>${{name}}</span>
          <span class=\"rel-tag\">${{e.type}}</span>
        </div>`;
      }}).join('') || '<div style=\"font-size:11px; color:#64748b;\">No incoming connections</div>';

      listOutgoing.innerHTML = outgoing.map(e => {{
        const dst = rawNodes.find(n => n.id === e.to);
        const name = dst ? dst.label : e.to;
        return `<div class=\"rel-item\" onclick=\"selectAndFocusNode('${{e.to}}', true)\">
          <span>${{name}}</span>
          <span class=\"rel-tag\">${{e.type}}</span>
        </div>`;
      }}).join('') || '<div style=\"font-size:11px; color:#64748b;\">No outgoing connections</div>';

      drawer.classList.add('open');
    }};

    network.on('click', (params) => {{
      if (params.nodes.length > 0) {{
        selectAndFocusNode(params.nodes[0]);
      }}
    }});

    function isolateNeighborhood(centerId, depth = 3) {{
      const visitedNodes = new Set([centerId]);
      let currentLayer = new Set([centerId]);

      for (let i = 0; i < depth; i++) {{
        const nextLayer = new Set();
        rawEdges.forEach(e => {{
          if (currentLayer.has(e.from) && !visitedNodes.has(e.to)) {{
            visitedNodes.add(e.to);
            nextLayer.add(e.to);
          }}
          if (currentLayer.has(e.to) && !visitedNodes.has(e.from)) {{
            visitedNodes.add(e.from);
            nextLayer.add(e.from);
          }}
        }});
        currentLayer = nextLayer;
      }}

      const subNodesData = rawNodes.filter(n => visitedNodes.has(n.id)).map(n => {{
        const c = colorMap[n.group] || colorMap.class;
        return {{
          id: n.id,
          label: n.label,
          shape: n.shape || 'box',
          color: {{ background: c.bg, border: c.border }},
          font: {{ color: c.text, size: 12, face: 'Plus Jakarta Sans' }},
          meta: n
        }};
      }});

      const subEdgesData = [];
      rawEdges.forEach((e, idx) => {{
        if (visitedNodes.has(e.from) && visitedNodes.has(e.to)) {{
          let col = '#475569';
          let dashes = false;
          if (e.type === 'CALLS') col = '#38bdf8';
          if (e.type === 'INJECTS') {{ col = '#a855f7'; dashes = true; }}
          if (e.type === 'RENDERS') col = '#f472b6';
          if (e.type === 'IMPLEMENTS') {{ col = '#34d399'; dashes = true; }}
          if (e.type === 'CONTAINS') col = '#334155';

          subEdgesData.push({{
            id: 'sub_e_' + idx,
            from: e.from,
            to: e.to,
            arrows: 'to',
            dashes: dashes,
            color: {{ color: col, opacity: 0.7 }},
            width: e.type === 'INJECTS' ? 2 : 1.2,
            meta: e
          }});
        }}
      }});

      nodesDataSet.clear();
      nodesDataSet.add(subNodesData);
      edgesDataSet.clear();
      edgesDataSet.add(subEdgesData);

      document.getElementById('stat-visible-nodes').innerText = subNodesData.length.toLocaleString();
      network.fit({{ animation: true }});
    }}

    document.getElementById('btn-focus-mode').onclick = () => {{
      if (selectedNodeId) {{
        isolateNeighborhood(selectedNodeId, 2);
      }} else {{
        alert('Please click on any node first to focus its neighborhood.');
      }}
    }};

    document.getElementById('btn-calc-blast').onclick = () => {{
      if (selectedNodeId) {{
        isolateNeighborhood(selectedNodeId, 3);
      }}
    }};

    renderCategoryPills();
    applyFiltersAndRender(true);
  </script>
</body>
</html>
"""
        abs_output = os.path.abspath(output_file)
        with open(abs_output, "w", encoding="utf-8") as f:
            f.write(html_template)

        return abs_output
