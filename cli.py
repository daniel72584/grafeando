import os
import sys
import json
import argparse
from pathlib import Path
from typing import List

# Ensure local module imports work when running from any cwd
_pkg_root = str(Path(__file__).parent.resolve())
if _pkg_root not in sys.path:
    sys.path.insert(0, _pkg_root)


def get_server_path() -> str:
    current_dir = Path(__file__).parent.resolve()
    return str(current_dir / "server.py")


def get_python_path() -> str:
    venv_py = Path(__file__).parent.resolve() / "venv" / "bin" / "python"
    if venv_py.exists():
        return str(venv_py)
    return sys.executable


def detect_installed_ides() -> List[str]:
    home = Path.home()
    cwd = Path.cwd()
    detected = []

    # Check Antigravity / Gemini
    if (home / ".gemini").exists() or (cwd / ".gemini").exists() or (cwd / ".agents").exists():
        detected.extend(["antigravity", "gemini"])

    # Check Claude
    claude_paths = [
        home / "Library" / "Application Support" / "Claude",
        home / ".config" / "Claude",
        cwd / ".claude"
    ]
    if any(p.exists() for p in claude_paths):
        detected.append("claude")

    # Check Cursor
    if (home / ".cursor").exists() or (cwd / ".cursor").exists():
        detected.append("cursor")

    # Check Windsurf
    if (home / ".codeium" / "windsurf").exists() or (cwd / ".windsurf").exists():
        detected.append("windsurf")

    # Check Continue
    if (home / ".continue").exists() or (cwd / ".continue").exists():
        detected.append("continue")

    # Check Codex
    if (home / ".codex").exists() or (cwd / ".codex").exists():
        detected.append("codex")

    # Default to antigravity & gemini if no specific IDE folder exists
    if not detected:
        detected = ["antigravity", "gemini"]

    return list(set(detected))


def install_mcp_config(platform: str, project_scoped: bool = False):
    import shutil

    python_bin = get_python_path()
    server_script = get_server_path()

    if project_scoped or shutil.which("grafeando"):
        mcp_entry = {
            "command": "grafeando",
            "args": ["server"]
        }
    else:
        mcp_entry = {
            "command": python_bin,
            "args": [server_script]
        }

    home = Path.home()
    cwd = Path.cwd()

    if platform == "auto":
        target_platforms = set(detect_installed_ides())
        scope_str = "Project" if project_scoped else "Global"
        print(f"🔍 Auto-detected installed IDE targets ({scope_str}): {', '.join(sorted(target_platforms))}")
    elif platform == "all":
        target_platforms = {"antigravity", "gemini", "claude", "cursor", "windsurf", "continue", "codex"}
    else:
        target_platforms = {platform}

    configs_to_update = []

    if "antigravity" in target_platforms or "gemini" in target_platforms:
        if project_scoped:
            configs_to_update.append(cwd / ".agents" / "mcp_config.json")
            configs_to_update.append(cwd / ".gemini" / "mcp.json")
        else:
            configs_to_update.append(home / ".gemini" / "antigravity-ide" / "mcp.json")

    if "claude" in target_platforms:
        if project_scoped:
            configs_to_update.append(cwd / ".claude" / "mcp.json")
        else:
            if sys.platform == "darwin":
                configs_to_update.append(home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json")
            elif sys.platform == "win32":
                appdata = os.environ.get("APPDATA", str(home / "AppData" / "Roaming"))
                configs_to_update.append(Path(appdata) / "Claude" / "claude_desktop_config.json")
            else:
                configs_to_update.append(home / ".config" / "Claude" / "claude_desktop_config.json")

    if "cursor" in target_platforms:
        if project_scoped:
            configs_to_update.append(cwd / ".cursor" / "mcp.json")
        else:
            configs_to_update.append(home / ".cursor" / "mcp.json")

    if "windsurf" in target_platforms:
        if project_scoped:
            configs_to_update.append(cwd / ".windsurf" / "mcp.json")
        else:
            configs_to_update.append(home / ".codeium" / "windsurf" / "mcp_config.json")

    if "continue" in target_platforms:
        if project_scoped:
            configs_to_update.append(cwd / ".continue" / "config.json")
        else:
            configs_to_update.append(home / ".continue" / "config.json")

    if "codex" in target_platforms:
        if project_scoped:
            configs_to_update.append(cwd / ".codex" / "mcp.json")
        else:
            configs_to_update.append(home / ".codex" / "mcp.json")

    for config_path in configs_to_update:
        try:
            config_path.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if config_path.exists():
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    data = {}

            if "mcpServers" not in data or not isinstance(data["mcpServers"], dict):
                data["mcpServers"] = {}

            data["mcpServers"]["grafeando"] = mcp_entry

            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)

            scope_label = "Project" if project_scoped else "Global"
            print(f"✅ [{scope_label}] Installed grafeando MCP server config at: {config_path}")

        except Exception as e:
            print(f"⚠️ Could not update config at {config_path}: {e}")

    # Also install assistant SKILL.md and AGENTS.md rule if project or global directory exists
    agents_dir = (cwd / ".agents") if project_scoped else (home / ".gemini" / "config")
    skill_dir = agents_dir / "skills" / "grafeando"
    try:
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_file = skill_dir / "SKILL.md"
        with open(skill_file, "w", encoding="utf-8") as f:
            f.write(f"""---
name: grafeando
description: Local multi-language graph context engine for blast radius analysis, call graph queries, and token reduction across Python, NestJS, React, Go, Java, JSON, SQL, MD, CSV, PDF.
---

# Grafeando Code Context Skill

Use `grafeando` to query code change blast radius and dependency relationships before editing files.

## Available MCP Tools
- `check_repo_sync(path=".", auto_pull=True)`: Verifies repository and Grafeando MCP freshness against remote upstream and safely fast-forward pulls updates when the working tree is clean.
- `index_codebase(path)`: Indexes source code, AST entities, call graphs, React components, and dependency injections into LadybugDB graph database (parallel AST scan + batched graph wiring).
- `get_blast_radius(symbol_name, depth=3)`: Calculates impact radius for functions, components, services, or SQL tables.
- `export_graph_html(output_file)`: Exports an interactive standalone HTML graph visualizer with multi-select filters, 300 random node default limit with Show More pagination, search, and blast radius inspector.
""")
        print(f"✅ Installed Assistant Skill at: {skill_file}")

        agents_file = agents_dir / "AGENTS.md"
        rule_section = """## grafeando

This project uses Grafeando graph context engine for AST dependency mapping, call graph analysis, and blast radius calculations.

Rules:
- At the start of a session (or when a sync notice appears), call `check_repo_sync(path=".", auto_pull=True)` to pull the latest repository and Grafeando MCP updates when the working tree is clean.
- Before modifying shared functions, classes, components, services, or database schemas, call `get_blast_radius(symbol_name, depth=3)` to assess downstream impact.
- For codebase, architecture, or relationship queries, run `index_codebase(".")` if not indexed, and query the graph instead of reading raw files or running blanket greps.
- Review blast radius results to inspect dependent callers and imports, ensuring zero breaking changes.
- After creating new modules, services, or exports (or after pulling upstream updates), trigger `index_codebase(".")` to keep the AST context engine updated.
"""
        existing_content = ""
        if agents_file.exists():
            with open(agents_file, "r", encoding="utf-8") as f:
                existing_content = f.read()

        if "## grafeando" not in existing_content:
            prefix = "\n" if existing_content and not existing_content.endswith("\n") else ""
            with open(agents_file, "a", encoding="utf-8") as f:
                f.write(prefix + rule_section)
            print(f"✅ Installed AGENTS.md rule at: {agents_file}")
        elif "check_repo_sync" not in existing_content:
            import re
            updated_content = re.sub(
                r"## grafeando\b.*?(?=\n## |\Z)",
                rule_section.rstrip("\n"),
                existing_content,
                count=1,
                flags=re.DOTALL,
            )
            if not updated_content.endswith("\n"):
                updated_content += "\n"
            with open(agents_file, "w", encoding="utf-8") as f:
                f.write(updated_content)
            print(f"✅ Updated AGENTS.md rule with sync policy at: {agents_file}")
    except Exception as e:
        print(f"⚠️ Could not write skill or rule file: {e}")

    # Install git post-commit auto-indexing hook if inside a git repository
    git_hooks_dir = cwd / ".git" / "hooks"
    if git_hooks_dir.exists():
        try:
            hook_file = git_hooks_dir / "post-commit"
            hook_script = f"""#!/bin/sh
# Grafeando automatic post-commit AST graph index update (AST-only, ~43ms, 0 API cost)
if command -v grafeando >/dev/null 2>&1; then
    grafeando index . >/dev/null 2>&1 &
elif [ -f "{python_bin}" ]; then
    "{python_bin}" "{server_script}" index . >/dev/null 2>&1 &
fi
"""
            with open(hook_file, "w", encoding="utf-8") as f:
                f.write(hook_script)
            os.chmod(hook_file, 0o755)
            print(f"✅ Installed Git post-commit auto-indexing hook at: {hook_file}")
        except Exception as e:
            print(f"⚠️ Could not install git post-commit hook: {e}")


def migrate_environment_and_db(platform: str = "auto", project_scoped: bool = False):
    """
    Migrates Grafeando installation from legacy Kùzu to LadybugDB:
    1. Upgrades Python environment package from kuzu to ladybug.
    2. Re-indexes / regenerates the .grafeando_db using LadybugDB.
    3. Reinstalls and refreshes MCP server configurations across IDEs.
    4. Updates SKILL.md and AGENTS.md rules.
    """
    print("🐞 Starting Grafeando migration from Kùzu to LadybugDB...")

    # Step 1: Upgrading python dependency
    python_bin = get_python_path()
    print(f"📦 Upgrading package dependency to ladybug using {python_bin}...")
    try:
        import subprocess
        subprocess.run([python_bin, "-m", "pip", "install", "--upgrade", "ladybug>=0.22.0"], check=False)
    except Exception as e:
        print(f"⚠️ Pip upgrade notice: {e}")

    # Step 2: Refreshing MCP config across IDEs
    print("🔧 Updating MCP configuration across detected IDE platforms...")
    install_mcp_config(platform=platform, project_scoped=project_scoped)

    # Step 3: Cleanly regenerate local database with LadybugDB
    cwd = Path.cwd()
    db_path = cwd / ".grafeando_db"
    if db_path.exists():
        print(f"🔄 Resetting legacy database at {db_path} for LadybugDB...")
        try:
            if db_path.is_dir():
                import shutil
                shutil.rmtree(db_path, ignore_errors=True)
            else:
                db_path.unlink(missing_ok=True)
        except Exception as e:
            print(f"⚠️ Could not reset old database: {e}")

    print("⚡ Re-indexing codebase with LadybugDB graph context engine...")
    try:
        try:
            from grafeando.server import index_codebase
        except ImportError:
            from server import index_codebase
        msg = index_codebase(str(cwd))
        print(f"✅ {msg}")
    except Exception as e:
        print(f"⚠️ Re-indexing notice: {e}")

    print("\n✨ Migration to LadybugDB complete! Grafeando MCP server is up to date and active.")


def main():
    parser = argparse.ArgumentParser(
        prog="grafeando",
        description="Grafeando: Local Multi-Language Code Context & Graph Engine MCP Server"
    )
    subparsers = parser.add_subparsers(dest="command")

    # Install command
    install_parser = subparsers.add_parser("install", help="Install grafeando MCP server config into IDEs")
    install_parser.add_argument("--project", action="store_true", help="Force project-scoped installation in current workspace")
    install_parser.add_argument("--global", dest="global_only", action="store_true", help="Force global user home profile installation only")
    install_parser.add_argument(
        "--platform",
        choices=["auto", "all", "antigravity", "gemini", "claude", "cursor", "windsurf", "continue", "codex"],
        default="auto",
        help="Target IDE platform (default: auto - detects installed IDEs)"
    )

    # Migrate command (from Kùzu to LadybugDB)
    migrate_parser = subparsers.add_parser("migrate", help="Migrate Grafeando from legacy Kùzu to LadybugDB")
    migrate_parser.add_argument("--project", action="store_true", help="Force project-scoped migration in current workspace")
    migrate_parser.add_argument(
        "--platform",
        choices=["auto", "all", "antigravity", "gemini", "claude", "cursor", "windsurf", "continue", "codex"],
        default="auto",
        help="Target IDE platform (default: auto - detects installed IDEs)"
    )

    # Index command
    index_parser = subparsers.add_parser("index", help="Index codebase at given directory path")
    index_parser.add_argument("path", nargs="?", default=".", help="Directory path to index (default: current directory)")

    # HTML / Visualizer command
    html_parser = subparsers.add_parser("html", help="Generate standalone interactive HTML graph visualizer")
    html_parser.add_argument("-o", "--output", default="grafeando-graph.html", help="Output HTML file path (default: grafeando-graph.html)")
    html_parser.add_argument("--open", action="store_true", default=True, help="Automatically open generated HTML file in default browser (default: True)")
    html_parser.add_argument("--no-open", dest="open", action="store_false", help="Do not open browser after generating")

    # Export command (alias for html)
    export_parser = subparsers.add_parser("export", help="Export codebase graph (HTML, etc.)")
    export_parser.add_argument("-o", "--output", default="grafeando-graph.html", help="Output file path")
    export_parser.add_argument("--open", action="store_true", default=True, help="Automatically open generated file in browser")
    export_parser.add_argument("--no-open", dest="open", action="store_false", help="Do not open browser after generating")

    # Server command
    subparsers.add_parser("server", help="Run grafeando MCP server on stdio")

    # Web Playground command
    web_parser = subparsers.add_parser("web", help="Launch interactive web landing page & upload graph explorer")
    web_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    web_parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    web_parser.add_argument("--open", action="store_true", default=True, help="Open browser automatically")
    web_parser.add_argument("--no-open", dest="open", action="store_false", help="Do not open browser automatically")

    args = parser.parse_args()

    if args.command == "install":
        cwd = Path.cwd()
        is_workspace = args.project or (not args.global_only and any((cwd / item).exists() for item in [".git", "package.json", "setup.py", "go.mod", "pom.xml", "Cargo.toml"]))

        if is_workspace:
            print(f"🚀 Installing Grafeando MCP Server into Project Workspace '{cwd.name}'...")
            install_mcp_config(platform=args.platform, project_scoped=True)

        if not args.project:
            print(f"🚀 Ensuring Global IDE Profile Configurations...")
            install_mcp_config(platform=args.platform, project_scoped=False)

        if is_workspace:
            print("\n⚡ Running initial AST indexing on workspace...")
            try:
                try:
                    from grafeando.server import index_codebase
                except ImportError:
                    from server import index_codebase
                msg = index_codebase(str(cwd))
                print(f"✅ {msg}")
            except Exception as e:
                print(f"⚠️ Initial indexing warning: {e}")

        print("\n✨ Grafeando installation complete! Open your AI assistant IDE and ask questions or use get_blast_radius.")

    elif args.command == "migrate":
        cwd = Path.cwd()
        is_workspace = args.project or any((cwd / item).exists() for item in [".git", "package.json", "setup.py", "go.mod", "pom.xml", "Cargo.toml"])
        migrate_environment_and_db(platform=args.platform, project_scoped=is_workspace)

    elif args.command == "index":
        try:
            from grafeando.server import index_codebase
        except ImportError:
            from server import index_codebase
        msg = index_codebase(args.path)
        print(msg)

    elif args.command in ("html", "export"):
        try:
            from grafeando.server import get_graph_db, index_codebase
        except ImportError:
            from server import get_graph_db, index_codebase
        
        # Ensure codebase is indexed
        db_path = Path.cwd() / ".grafeando_db"
        if not db_path.exists():
            print("📦 No .grafeando_db found, indexing current directory first...")
            index_codebase(str(Path.cwd()))
        
        db = get_graph_db()
        out_file = args.output or "grafeando-graph.html"
        out_path = db.export_graph_html(out_file)
        print(f"✅ Generated interactive graph explorer at: {out_path}")
        
        if getattr(args, "open", True):
            try:
                import webbrowser
                webbrowser.open(f"file://{out_path}")
            except Exception:
                pass

    elif args.command == "server":
        try:
            from grafeando.server import mcp
        except ImportError:
            from server import mcp
        mcp.run(transport="stdio")

    elif args.command == "web":
        import uvicorn
        url = f"http://{args.host}:{args.port}"
        print(f"🌐 Starting Grafeando Web Playground at {url} ...")
        if getattr(args, "open", True):
            try:
                import threading
                import webbrowser
                threading.Timer(0.8, lambda: webbrowser.open(url)).start()
            except Exception:
                pass
        uvicorn.run("web_api:app", host=args.host, port=args.port)

    else:
        parser.print_help()



if __name__ == "__main__":
    main()
