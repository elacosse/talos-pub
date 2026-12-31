"""Run synthetic Talos Pi and paper-tool checks against a local model server."""

import argparse
import json
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from talos.agent import AgentRunner
from talos.backends.pi_local import run_pi
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.papers.session import PaperSession
from talos.papers.tools import PAPER_TOOLS
from talos.vault import VaultSandbox


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001/v1")
    parser.add_argument("--model", default="qwen3.8-pi")
    parser.add_argument("--fixtures", type=Path, default=Path(__file__).parent / "fixtures")
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("mode", choices=("probe", "errors", "photo", "page", "pages", "paper"))
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="talos-llama-smoke-") as directory:
        root = Path(directory)
        store = ConversationStore(root / "test.db")
        channel = ChannelConfig(
            name="synthetic",
            title="Synthetic",
            zotero_group_id="synthetic",
            max_tool_steps=20,
            pi_context_window=65536,
            pi_max_output_tokens=args.max_tokens
            if args.max_tokens is not None
            else (2048 if args.mode == "paper" else 512),
            pi_timeout_seconds=600 if args.mode == "paper" else 300,
        )
        sandbox = VaultSandbox(VaultConfig(path=root), channel)
        started = time.monotonic()
        if args.mode == "paper":
            pdf = root / "DataLake/Papers/synthetic_paper.pdf"
            pdf.parent.mkdir(parents=True)
            shutil.copy(args.fixtures / "synthetic_paper.pdf", pdf)
            prior = root / "Notes/Memory-Latency-Tradeoffs.md"
            prior.parent.mkdir(parents=True)
            prior.write_text(
                "# Memory-Latency Tradeoffs\n\n"
                "Unified-memory workstations share bandwidth between KV cache and vision prefill. "
                "Interactive tool agents care about p95 tail latency, not just batch throughput.\n",
                encoding="utf-8",
            )
            (root / "Papers").mkdir(parents=True)
            runner = AgentRunner(AgentConfig(backend="pi", base_url=args.base_url, model=args.model), store)
            reply = runner.run_turn(
                sandbox,
                "Review DataLake/Papers/synthetic_paper.pdf. Inspect all 3 pages (use paper_text and "
                "view_paper_pages so you visually check Figure 1 on page 2), search the vault for related notes, "
                "write a structured # Academic Reading Notes markdown file to Papers/Adaptive-Cache-Partitioning.md "
                "including Connections and Limitations, and reply with a concise summary citing the Figure 1 p95 "
                "latencies.",
            )
            note_path = root / "Papers/Adaptive-Cache-Partitioning.md"
            note_text = note_path.read_text(encoding="utf-8") if note_path.is_file() else ""
            with sqlite3.connect(root / "test.db") as connection:
                tool_calls = list(connection.execute("SELECT tool_name, is_error FROM tool_logs"))
                pages = list(connection.execute("SELECT page, total FROM paper_review_pages ORDER BY page"))
                receipts = list(connection.execute("SELECT kind, data FROM paper_job_receipts"))
                metrics = [
                    {
                        "seconds": row[0],
                        "tool_calls": json.loads(row[1]).get("tool_calls", 0),
                        "failures": json.loads(row[1]).get("tool_failures", 0),
                    }
                    for row in connection.execute(
                        "SELECT duration_seconds, request_json FROM model_calls WHERE channel = 'synthetic-papers'"
                    )
                ]
            timeout_channel = ChannelConfig(
                name="synthetic-timeout",
                title="Synthetic Timeout",
                zotero_group_id="synthetic",
                max_tool_steps=20,
                pi_context_window=65536,
                pi_max_output_tokens=512,
                pi_timeout_seconds=1,
            )
            timeout_sandbox = VaultSandbox(VaultConfig(path=root), timeout_channel)
            timeout_reply = runner.run_turn(
                timeout_sandbox,
                "Review DataLake/Papers/synthetic_paper.pdf and write a note to Papers/Timeout-Check.md.",
            )
            with sqlite3.connect(root / "test.db") as connection:
                timeout_receipts = list(
                    connection.execute(
                        "SELECT r.kind, r.data FROM paper_job_receipts r "
                        "JOIN paper_jobs j ON j.id = r.job_id WHERE j.channel LIKE 'synthetic-timeout:%'"
                    )
                )
                timeout_writes = list(
                    connection.execute("SELECT tool_name, is_error FROM tool_logs WHERE channel = 'synthetic-timeout'")
                )
            print(
                json.dumps(
                    {
                        "mode": args.mode,
                        "seconds": round(time.monotonic() - started, 2),
                        "note_written": note_path.is_file(),
                        "note_chars": len(note_text),
                        "note_has_heading": "# Academic Reading Notes" in note_text,
                        "note_mentions_latencies": "41.2" in note_text and "18.7" in note_text,
                        "note_mentions_connection": "Memory-Latency-Tradeoffs" in note_text,
                        "reply_mentions_latencies": "41.2" in reply and "18.7" in reply,
                        "tool_calls": tool_calls,
                        "pages_supplied": pages,
                        "receipts": receipts,
                        "metrics": metrics,
                        "timeout_reply": timeout_reply,
                        "timeout_receipts": timeout_receipts,
                        "timeout_writes": timeout_writes,
                        "reply": reply,
                    },
                    ensure_ascii=False,
                )
            )
            return
        if args.mode == "photo":
            photo = root / "DataLake/imgs/shapes.jpg"
            photo.parent.mkdir(parents=True)
            shutil.copy(args.fixtures / "shapes.jpg", photo)
            runner = AgentRunner(AgentConfig(backend="pi", base_url=args.base_url, model=args.model), store)
            text = runner.run_turn(
                sandbox,
                "Use view_photo and describe the two shapes, their colours and positions.",
                attachments=["DataLake/imgs/shapes.jpg"],
            )
            with sqlite3.connect(root / "test.db") as connection:
                calls = list(connection.execute("SELECT tool_name, is_error FROM tool_logs"))
            assert ("view_photo", 0) in calls, f"Photo tool did not succeed: {calls}"
            assert all(word in text.lower() for word in ("red", "square", "blue", "circle")), text
            print(json.dumps({"mode": args.mode, "seconds": round(time.monotonic() - started, 2), "reply": text}))
            return

        calls = []
        coverage = ""
        if args.mode in ("probe", "errors"):
            tools = [
                {
                    "name": "probe",
                    "description": "Retrieve the test code.",
                    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                }
            ]

            def execute(name, arguments):
                calls.append(name)
                return (
                    ("Synthetic permission denied.", True) if args.mode == "errors" else "The test code is ORANGE-73."
                )

            prompt = "Use the probe tool, then " + (
                "report any error." if args.mode == "errors" else "repeat the code exactly."
            )
        else:
            pdf = root / "DataLake/Papers/shapes.pdf"
            pdf.parent.mkdir(parents=True)
            shutil.copy(args.fixtures / "shapes.pdf", pdf)
            paper = PaperSession(sandbox, store)
            tools = PAPER_TOOLS

            def execute(name, arguments):
                calls.append(name)
                return paper.execute(name, arguments)

            prompt = (
                "Call view_paper_page with rel_path DataLake/Papers/shapes.pdf and page 1, then describe the shapes and colours."
                if args.mode == "page"
                else "Call view_paper_pages with rel_path DataLake/Papers/shapes.pdf and pages [1,2], then describe each page."
            )

        def invoke(message: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
            return run_pi(
                root,
                message,
                tools,
                execute,
                max_steps=4,
                base_url=args.base_url,
                model=args.model,
                system_prompt="Use the requested tool and report errors honestly.",
                timeout_seconds=timeout,
                max_output_tokens=512,
                context_window=65536,
            )

        result = invoke(prompt, 300)
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        messages = [
            event["message"]
            for event in events
            if event.get("type") == "message_end" and event.get("message", {}).get("role") == "assistant"
        ]
        text = " ".join(
            part.get("text", "")
            for message in messages
            for part in message.get("content", [])
            if part.get("type") == "text"
        )
        assert result.returncode == 0, result.stderr
        if args.mode == "probe":
            assert "probe" in calls and "ORANGE-73" in text, (calls, text)
        elif args.mode == "errors":
            assert "probe" in calls and any(
                event.get("type") == "tool_execution_end" and event.get("isError") for event in events
            )
            try:
                invoke("Say hello.", 1)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("Expected a Pi process timeout")
        else:
            coverage = paper.coverage()
            expected = ("red", "square", "blue", "circle") + (("green", "yellow") if args.mode == "pages" else ())
            expected_tool = "view_paper_page" if args.mode == "page" else "view_paper_pages"
            expected_coverage = "1/2 pages supplied" if args.mode == "page" else "2/2 pages supplied"
            assert expected_tool in calls and expected_coverage in coverage, (calls, coverage)
            assert all(word in text.lower() for word in expected), text
        print(
            json.dumps(
                {
                    "mode": args.mode,
                    "seconds": round(time.monotonic() - started, 2),
                    "calls": calls,
                    "coverage": coverage,
                    "reply": text,
                }
            )
        )


if __name__ == "__main__":
    main()
