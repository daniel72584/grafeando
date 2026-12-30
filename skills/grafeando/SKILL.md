---
name: grafeando
description: >-
  Local multi-language AST dependency graph and context engine for 3-hop blast
  radius analysis, call graph queries, interactive HTML graph exports, and token
  reduction across Python, TypeScript/JavaScript (React, NestJS), Go, Java, SQL,
  JSON, Markdown, CSV, and PDF. Use before refactoring shared symbols, exploring
  codebase architecture, tracing callers or dependencies, or generating a visual
  dependency map.
---

# Grafeando Code Context Skill

Grafeando parses your repository with local multi-language AST parsers into an embedded LadybugDB graph database and exposes fast relationship queries over MCP—eliminating blind grep scans and preventing accidental breaking changes.

## Available MCP Tools

- **`check_repo_sync(path=".", auto_pull=True)`**
  Verifies whether the workspace repository (and the Grafeando engine) is up to date with its upstream git remote, safely fast-forward pulling when the working tree is clean.
- **`index_codebase(path=".")`**
  Performs parallel AST parsing across Python (`.py`), TypeScript/JavaScript (`.ts`, `.tsx`, `.js`, `.jsx`), Go (`.go`), Java (`.java`), SQL (`.sql`), JSON (`.json`), Markdown (`.md`), CSV (`.csv`), and PDF (`.pdf`), storing files, classes, functions, React JSX render trees, call edges, and DI injections in `.grafeando_db`.
- **`get_blast_radius(symbol_name, depth=3)`**
  Traverses upstream callers, parent React components, and dependent injected services up to `depth` hops away from `symbol_name` so you can inspect every affected location before editing.
- **`export_graph_html(output_file="grafeando-graph.html")`**
  Generates a standalone, interactive physics-based HTML graph explorer with category filters, search autocomplete, node inspector drawer, and 1–3 hop blast-radius isolation.

## Recommended Workflow

1. **Sync & Index Once Per Session**
   - At session start, call `check_repo_sync(path=".", auto_pull=True)`.
   - Ensure the workspace graph is indexed by calling `index_codebase(".")` before answering architecture or dependency questions.
2. **Check Blast Radius Before Modifying Shared Code**
   - Before changing signatures, return shapes, props, services, or SQL schemas, run `get_blast_radius(symbol_name, depth=3)`.
   - Inspect all returned `impacted_callers` and `dependent_injections` and update affected call sites in the same change so zero regressions are introduced.
3. **Keep the Graph Fresh**
   - After creating new modules, components, services, or exports, call `index_codebase(".")` to refresh `.grafeando_db`.
