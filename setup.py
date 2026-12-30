from setuptools import setup, find_packages

setup(
    name="grafeando",
    version="1.0.0",
    description="Local Multi-Language Code Context Engine MCP Server for Blast Radius Analysis & Token Savings",
    author="Daniel Ortiz",
    author_email="daniel72584@gmail.com",
    url="https://daniel72584.github.io/grafeando",
    packages=find_packages(),
    py_modules=["server", "parser", "graph_engine", "cli", "web_api"],
    install_requires=[
        "mcp>=2.2.0",
        "ladybug>=0.22.0",
        "tree-sitter>=0.22.0",
        "tree-sitter-python>=0.21.0",
        "tree-sitter-typescript>=0.23.0",
        "tree-sitter-javascript>=0.25.0",
        "tree-sitter-go>=0.25.0",
        "tree-sitter-java>=0.23.0",
        "sqlglot>=30.0.0",
        "pypdf>=6.21.3",
        "starlette>=0.37.0",
        "uvicorn>=0.29.0",
        "python-multipart>=0.0.9",
    ],
    entry_points={
        "console_scripts": [
            "grafeando = cli:main",
        ],
    },
    python_requires=">=3.9",
)
