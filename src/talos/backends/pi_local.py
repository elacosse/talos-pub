"""Run Pi against an OpenAI-compatible endpoint with per-turn Talos tools."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .mcp_broker import ToolBroker, ToolOutput

logger = logging.getLogger(__name__)

_EXTENSION_TEMPLATE = """import { readFileSync } from "node:fs";
import { createConnection } from "node:net";

const SOCKET = __SOCKET__;
const TOOLS = JSON.parse(readFileSync(__TOOLS__, "utf8"));

function callBroker(name, args) {
  return new Promise((resolve, reject) => {
    const client = createConnection(SOCKET);
    let buf = "";
    let settled = false;
    const done = (fn, val) => {
      if (!settled) {
        settled = true;
        fn(val);
      }
    };
    client.setTimeout(180000, () => client.destroy(new Error("Tool broker timed out")));
    client.on("connect", () => {
      client.write(JSON.stringify({ op: "call", name, arguments: args ?? {} }) + "\\n");
    });
    client.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      const nl = buf.indexOf("\\n");
      if (nl !== -1) {
        client.end();
        try {
          done(resolve, JSON.parse(buf.slice(0, nl)));
        } catch (err) {
          done(reject, err);
        }
      }
    });
    client.on("error", (err) => done(reject, err));
    client.on("close", () => done(reject, new Error("Tool broker closed without replying")));
  });
}

export default function (pi) {
  for (const tool of TOOLS) {
    pi.registerTool({
      name: tool.name,
      label: tool.name,
      description: tool.description || tool.name,
      parameters: tool.inputSchema || { type: "object", properties: {} },
      async execute(_id, params) {
        const reply = await callBroker(tool.name, params);
        const content = Array.isArray(reply.content)
          ? reply.content
          : [{ type: "text", text: String(reply.text ?? "") }];
        return { content, details: {}, ...(reply.isError ? { isError: true } : {}) };
      },
    });
  }
}
"""


def _prepare_session_dir(session_dir: str | Path | None) -> Path | None:
    if not session_dir:
        return None
    target = Path(session_dir).expanduser()
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".talos-write-test"
        probe.touch()
        probe.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Pi session directory %s is not writable (%s); falling back to --no-session", target, exc)
        return None
    return target


def run_pi(
    root: Path,
    prompt: str,
    tools: list[dict[str, Any]],
    execute: Callable[[str, dict[str, Any]], ToolOutput],
    *,
    max_steps: int,
    base_url: str,
    model: str,
    system_prompt: str,
    api_key: str = "local",
    timeout_seconds: int = 330,
    max_output_tokens: int = 8192,
    context_window: int = 131072,
    reasoning: str | None = None,
    session_dir: str | Path | None = None,
    on_reject: Callable[[str, dict[str, Any] | None, str], None] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    if not model or not base_url:
        raise ValueError("Pi requires a model and an OpenAI-compatible base URL")
    with tempfile.TemporaryDirectory(prefix="talos-pi-") as directory:
        home = Path(directory)
        socket_path = home / "mcp.sock"
        prompt_path = home / "system-prompt.txt"
        prompt_path.write_text(system_prompt, encoding="utf-8")
        model_entry: dict[str, Any] = {
            "id": model,
            "input": ["text", "image"],
            "contextWindow": context_window,
            "maxTokens": max_output_tokens,
        }
        if reasoning is not None:
            model_entry["reasoning"] = True
        (home / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        "talos-local": {
                            "baseUrl": base_url,
                            "api": "openai-completions",
                            "apiKey": api_key,
                            "compat": {
                                "supportsDeveloperRole": False,
                                "supportsReasoningEffort": reasoning is not None,
                                "supportsStore": False,
                            },
                            "models": [model_entry],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        tools_path = home / "tools.json"
        tools_path.write_text(json.dumps(tools), encoding="utf-8")
        extension_path = home / "talos-tools.mjs"
        extension_path.write_text(
            _EXTENSION_TEMPLATE.replace("__SOCKET__", json.dumps(str(socket_path))).replace(
                "__TOOLS__", json.dumps(str(tools_path))
            ),
            encoding="utf-8",
        )
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE") if key in os.environ}
        env.update({"HOME": directory, "PI_CODING_AGENT_DIR": directory, "PI_OFFLINE": "1"})
        resolved_session_dir = _prepare_session_dir(session_dir)
        command = [
            "pi",
            "--provider",
            "talos-local",
            "--model",
            model,
            *(["--session-dir", str(resolved_session_dir)] if resolved_session_dir is not None else ["--no-session"]),
            "--no-approve",
            "--no-builtin-tools",
            "--no-extensions",
            "--no-mcp",
            "--extension",
            str(extension_path),
            "--no-context-files",
            "--system-prompt",
            str(prompt_path),
            "--no-skills",
            "--no-prompt-templates",
            "--mode",
            "json",
            "--print",
        ]
        if reasoning is not None:
            command.extend(["--thinking", "off" if reasoning == "none" else reasoning])
        with ToolBroker(socket_path, tools, execute, max_steps=max_steps, on_reject=on_reject):
            return subprocess.run(
                command,
                input=prompt.encode("utf-8"),
                cwd=root,
                env=env,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
