#!/usr/bin/env python3
"""comfyui-cli — Command-line interface for ComfyUI.

Queue workflows, monitor jobs, download results. No browser needed.
"""

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

from .client import ComfyUIClient

CONFIG_DIR = Path.home() / ".config" / "comfyui-cli"
CONFIG_FILE = CONFIG_DIR / "config.json"


def load_config() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text())
    return {}


def save_config(config: dict):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(config, indent=2))


def get_client(args) -> ComfyUIClient:
    config = load_config()
    host = getattr(args, "host", None) or config.get("host", "127.0.0.1:8188")
    return ComfyUIClient(host=host)


# ── Commands ───────────────────────────────────────────────────

def cmd_status(args):
    """Show server status and GPU info."""
    client = get_client(args)
    try:
        stats = client.system_stats()
        queue = client.get_queue()
    except Exception as e:
        print(f"❌ Cannot connect to {client.host}: {e}")
        sys.exit(1)

    print(f"✅ Connected to {client.host}")
    print()

    # System info
    sys_info = stats.get("system", {})
    print(f"ComfyUI v{sys_info.get('comfyui_version', '?')}")
    print(f"Python {sys_info.get('python_version', '?')}")
    print(f"PyTorch {sys_info.get('torch_version', '?')}")
    print()

    # GPU info
    for i, gpu in enumerate(stats.get("devices", [])):
        name = gpu.get("name", "Unknown")
        vram_total = gpu.get("vram_total", 0) / (1024**3)
        vram_free = gpu.get("vram_free", 0) / (1024**3)
        vram_used = vram_total - vram_free
        print(f"GPU {i}: {name}")
        print(f"  VRAM: {vram_used:.1f}G / {vram_total:.1f}G ({vram_free:.1f}G free)")
        print()

    # Queue
    running = queue.get("queue_running", [])
    pending = queue.get("queue_pending", [])
    print(f"Queue: {len(running)} running, {len(pending)} pending")


def cmd_queue(args):
    """Queue a workflow for execution."""
    client = get_client(args)

    workflow = client.load_workflow(args.workflow)

    # Apply parameter overrides
    for override in (args.set or []):
        if "=" not in override:
            print(f"⚠️  Invalid override format: {override} (use Node.field=value)")
            continue
        path, value = override.split("=", 1)
        if "." not in path:
            print(f"⚠️  Invalid override format: {path} (use Node.field=value)")
            continue
        node, field = path.rsplit(".", 1)

        # Try to parse value as number/bool
        try:
            value = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            pass

        if not client.set_value(workflow, node, field, value):
            print(f"⚠️  Node '{node}' not found in workflow")

    # Randomize seed if requested
    if args.random_seed:
        for node_id, node in workflow.items():
            if "seed" in node.get("inputs", {}):
                node["inputs"]["seed"] = random.randint(0, 2**32 - 1)

    try:
        result = client.queue_prompt(workflow)
        prompt_id = result.get("prompt_id", "unknown")
        print(f"✅ Queued: {prompt_id}")

        if args.wait:
            print("⏳ Waiting for completion...")
            def progress_cb(running, pending):
                sys.stdout.write(f"\r  Queue: {running} running, {pending} pending  ")
                sys.stdout.flush()

            history = client.wait_for_completion(
                prompt_id,
                poll_interval=args.poll_interval,
                timeout=args.timeout,
                callback=progress_cb,
            )
            print()

            status = history.get("status", {})
            if status.get("status_str") == "error":
                print(f"❌ Execution failed")
                for msg in status.get("messages", []):
                    print(f"  {msg}")
                sys.exit(1)

            print(f"✅ Complete!")

            if args.output:
                files = client.download_outputs(prompt_id, args.output)
                for f in files:
                    print(f"  📥 {f}")

    except Exception as e:
        print(f"❌ Failed to queue: {e}")
        sys.exit(1)


def cmd_watch(args):
    """Watch queue status in real-time."""
    client = get_client(args)
    print(f"👀 Watching {client.host} (Ctrl+C to stop)")
    print()

    try:
        while True:
            try:
                queue = client.get_queue()
                running = queue.get("queue_running", [])
                pending = queue.get("queue_pending", [])

                timestamp = time.strftime("%H:%M:%S")
                line = f"[{timestamp}] Running: {len(running)} | Pending: {len(pending)}"

                if running:
                    # Show current job info
                    job = running[0]
                    if len(job) >= 3:
                        prompt_id = job[1][:8] if isinstance(job[1], str) else "?"
                        line += f" | Current: {prompt_id}..."

                sys.stdout.write(f"\r{line:<80}")
                sys.stdout.flush()

            except Exception as e:
                sys.stdout.write(f"\r⚠️  Connection error: {e:<60}")
                sys.stdout.flush()

            time.sleep(args.interval)

    except KeyboardInterrupt:
        print("\n👋 Done watching")


def cmd_history(args):
    """Show execution history."""
    client = get_client(args)
    history = client.get_history(max_items=args.limit)

    if not history:
        print("No history found.")
        return

    for prompt_id, entry in list(history.items())[:args.limit]:
        status = entry.get("status", {})
        status_str = status.get("status_str", "unknown")
        icon = "✅" if status_str == "success" else "❌" if status_str == "error" else "⏳"

        outputs = entry.get("outputs", {})
        file_count = sum(
            len(v.get("images", []) + v.get("gifs", []) + v.get("videos", []))
            for v in outputs.values()
        )

        print(f"{icon} {prompt_id[:12]}  status={status_str}  outputs={file_count}")


def cmd_download(args):
    """Download outputs from completed jobs."""
    client = get_client(args)
    output_dir = args.output or load_config().get("output_dir", ".")

    if args.prompt_id:
        # Download specific prompt
        files = client.download_outputs(args.prompt_id, output_dir)
        for f in files:
            print(f"📥 {f}")
        if not files:
            print("No outputs found for this prompt.")
        return

    # Download latest
    history = client.get_history(max_items=args.latest)
    downloaded = 0
    for prompt_id, entry in history.items():
        status = entry.get("status", {})
        if status.get("status_str") != "success":
            continue
        files = client.download_outputs(prompt_id, output_dir)
        for f in files:
            print(f"📥 {f}")
        downloaded += len(files)

    if downloaded == 0:
        print("No completed outputs to download.")


def cmd_models(args):
    """List available models."""
    client = get_client(args)
    model_type = args.type or "checkpoints"
    models = client.get_models(model_type)

    if not models:
        print(f"No {model_type} found (or unsupported type).")
        print("Types: checkpoints, loras, vaes, unets, clip, clip_vision")
        return

    print(f"📦 {model_type} ({len(models)}):")
    for m in models:
        print(f"  {m}")


def cmd_config(args):
    """Manage CLI configuration."""
    config = load_config()

    if args.action == "set":
        config[args.key] = args.value
        save_config(config)
        print(f"✅ {args.key} = {args.value}")

    elif args.action == "get":
        if args.key:
            print(config.get(args.key, "(not set)"))
        else:
            if not config:
                print("No configuration set. Use: comfyui-cli config set host <host:port>")
            for k, v in config.items():
                print(f"  {k} = {v}")

    elif args.action == "unset":
        if args.key in config:
            del config[args.key]
            save_config(config)
            print(f"✅ Removed {args.key}")


# ── Main ───────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog="comfyui-cli",
        description="Command-line interface for ComfyUI. Queue workflows, monitor jobs, download results.",
    )
    parser.add_argument("--host", help="ComfyUI server (host:port)")
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")

    sub = parser.add_subparsers(dest="command", help="Commands")

    # status
    p_status = sub.add_parser("status", help="Server status and GPU info")

    # queue
    p_queue = sub.add_parser("queue", help="Queue a workflow")
    p_queue.add_argument("workflow", help="Path to workflow JSON file")
    p_queue.add_argument("--set", action="append", help="Override: Node.field=value")
    p_queue.add_argument("--random-seed", action="store_true", help="Randomize all seeds")
    p_queue.add_argument("--wait", "-w", action="store_true", help="Wait for completion")
    p_queue.add_argument("--output", "-o", help="Download outputs to directory")
    p_queue.add_argument("--poll-interval", type=float, default=2.0, help="Poll interval (seconds)")
    p_queue.add_argument("--timeout", type=float, default=0, help="Timeout (0=infinite)")

    # watch
    p_watch = sub.add_parser("watch", help="Watch queue in real-time")
    p_watch.add_argument("--interval", type=float, default=2.0, help="Update interval")

    # history
    p_history = sub.add_parser("history", help="Show execution history")
    p_history.add_argument("--limit", type=int, default=10, help="Number of entries")

    # download
    p_download = sub.add_parser("download", help="Download outputs")
    p_download.add_argument("prompt_id", nargs="?", help="Specific prompt ID")
    p_download.add_argument("--output", "-o", help="Output directory")
    p_download.add_argument("--latest", type=int, default=1, help="Download N latest")

    # models
    p_models = sub.add_parser("models", help="List available models")
    p_models.add_argument("--type", "-t", help="Model type (checkpoints/loras/vaes/unets/clip)")

    # config
    p_config = sub.add_parser("config", help="Manage configuration")
    p_config.add_argument("action", choices=["set", "get", "unset"])
    p_config.add_argument("key", nargs="?")
    p_config.add_argument("value", nargs="?")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    commands = {
        "status": cmd_status,
        "queue": cmd_queue,
        "watch": cmd_watch,
        "history": cmd_history,
        "download": cmd_download,
        "models": cmd_models,
        "config": cmd_config,
    }

    commands[args.command](args)


if __name__ == "__main__":
    main()
