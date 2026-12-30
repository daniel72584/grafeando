#!/usr/bin/env node
/**
 * Self-bootstrapping stdio launcher for the Grafeando Antigravity Plugin MCP server.
 *
 * - Uses an existing `grafeando` CLI binary or local plugin virtualenv when available.
 * - Otherwise automatically provisions a Python 3.9+ virtualenv inside `${PLUGIN_DATA}/venv`
 *   and installs `${PLUGIN_ROOT}/requirements.txt`.
 * - Strictly routes all bootstrap/diagnostic logs to `stderr` so `stdout` remains clean
 *   for MCP JSON-RPC frames.
 */

import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const PLUGIN_ROOT = process.env.PLUGIN_ROOT
  ? path.resolve(process.env.PLUGIN_ROOT)
  : path.resolve(__dirname, "..");

const PLUGIN_DATA = process.env.PLUGIN_DATA
  ? path.resolve(process.env.PLUGIN_DATA)
  : path.join(os.homedir(), ".grafeando", "plugin-data");

const IS_WIN = process.platform === "win32";
const SERVER_PY = path.join(PLUGIN_ROOT, "server.py");
const REQUIREMENTS_TXT = path.join(PLUGIN_ROOT, "requirements.txt");

function logErr(msg) {
  process.stderr.write(`[grafeando-plugin] ${msg}\n`);
}

function venvPythonPath(venvDir) {
  return IS_WIN
    ? path.join(venvDir, "Scripts", "python.exe")
    : path.join(venvDir, "bin", "python");
}

function hasRequiredImports(pythonBin) {
  if (!fs.existsSync(pythonBin)) return false;
  const check = spawnSync(
    pythonBin,
    ["-c", "import mcp, ladybug, tree_sitter, sqlglot, pypdf"],
    { stdio: "ignore", timeout: 10000 }
  );
  return check.status === 0;
}

function hasGlobalGrafeandoCli() {
  const probe = IS_WIN
    ? spawnSync("where", ["grafeando"], { stdio: "ignore", timeout: 4000 })
    : spawnSync("which", ["grafeando"], { stdio: "ignore", timeout: 4000 });
  return probe.status === 0;
}

function findSystemPython() {
  const candidates = IS_WIN
    ? [
        ["py", ["-3"]],
        ["python", []],
        ["python3", []],
      ]
    : [
        ["python3", []],
        ["python", []],
      ];

  for (const [cmd, prefixArgs] of candidates) {
    const res = spawnSync(
      cmd,
      [
        ...prefixArgs,
        "-c",
        "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)",
      ],
      { stdio: "ignore", timeout: 5000 }
    );
    if (res.status === 0) {
      return { cmd, prefixArgs };
    }
  }
  return null;
}

function ensurePluginVenv() {
  const targetVenv = path.join(PLUGIN_DATA, "venv");
  const targetPy = venvPythonPath(targetVenv);
  const reqStat = fs.existsSync(REQUIREMENTS_TXT)
    ? String(fs.statSync(REQUIREMENTS_TXT).size)
    : "0";
  const stampFile = path.join(targetVenv, ".grafeando_ready");

  if (
    fs.existsSync(stampFile) &&
    fs.readFileSync(stampFile, "utf8").trim() === reqStat &&
    fs.existsSync(targetPy)
  ) {
    return targetPy;
  }

  if (hasRequiredImports(targetPy)) {
    fs.writeFileSync(stampFile, reqStat, "utf8");
    return targetPy;
  }

  const sysPy = findSystemPython();
  if (!sysPy) {
    logErr("Error: Python 3.9+ is required to run Grafeando MCP server, but none was found on PATH.");
    process.exit(1);
  }

  fs.mkdirSync(PLUGIN_DATA, { recursive: true });

  if (!fs.existsSync(targetPy)) {
    logErr(`Creating isolated Python environment in ${targetVenv}...`);
    const mkVenv = spawnSync(
      sysPy.cmd,
      [...sysPy.prefixArgs, "-m", "venv", targetVenv],
      { stdio: ["ignore", process.stderr, process.stderr] }
    );
    if (mkVenv.status !== 0) {
      logErr("Failed to create Python virtual environment.");
      process.exit(mkVenv.status || 1);
    }
  }

  logErr("Installing Grafeando dependencies into plugin environment (first-run setup)...");
  const pipInstall = spawnSync(
    targetPy,
    ["-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", REQUIREMENTS_TXT],
    { stdio: ["ignore", process.stderr, process.stderr] }
  );
  if (pipInstall.status !== 0) {
    logErr("Failed to install Python dependencies from requirements.txt.");
    process.exit(pipInstall.status || 1);
  }

  fs.writeFileSync(stampFile, reqStat, "utf8");
  logErr("Grafeando environment ready.");
  return targetPy;
}

function resolveLaunchCommand() {
  // 1. Local dev virtualenvs inside PLUGIN_ROOT
  for (const dirName of [".venv", "venv"]) {
    const candidatePy = venvPythonPath(path.join(PLUGIN_ROOT, dirName));
    if (hasRequiredImports(candidatePy)) {
      return { command: candidatePy, args: [SERVER_PY] };
    }
  }

  // 2. Pre-installed global `grafeando` CLI on PATH
  if (hasGlobalGrafeandoCli()) {
    return { command: "grafeando", args: ["server"] };
  }

  // 3. Persistent self-bootstrapped virtualenv in PLUGIN_DATA
  const bootstrappedPy = ensurePluginVenv();
  return { command: bootstrappedPy, args: [SERVER_PY] };
}

const { command, args } = resolveLaunchCommand();
const child = spawn(command, args, {
  stdio: "inherit",
  env: process.env,
});

for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"]) {
  process.on(sig, () => {
    if (!child.killed) {
      child.kill(sig);
    }
  });
}

child.on("error", (err) => {
  logErr(`Failed to start MCP process (${command}): ${err.message}`);
  process.exit(1);
});

child.on("exit", (code, signal) => {
  if (signal) {
    process.kill(process.pid, signal);
  } else {
    process.exit(code ?? 0);
  }
});
