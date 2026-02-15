"""ComfyUI API client — handles all communication with ComfyUI server."""

import json
import time
import uuid
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Optional


class ComfyUIClient:
    """Minimal, dependency-free client for ComfyUI's API."""

    def __init__(self, host: str = "127.0.0.1:8188", timeout: int = 10):
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = f"http://{self.host}"
        self.timeout = timeout
        self.client_id = str(uuid.uuid4())

    def _get(self, endpoint: str) -> dict:
        url = f"{self.host}{endpoint}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read())

    def _post(self, endpoint: str, data: dict) -> dict:
        url = f"{self.host}{endpoint}"
        payload = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read())

    # ── Server Status ──────────────────────────────────────────

    def system_stats(self) -> dict:
        """Get system stats including GPU info."""
        return self._get("/system_stats")

    def queue_status(self) -> dict:
        """Get queue status (running + pending counts)."""
        return self._get("/prompt")

    def get_queue(self) -> dict:
        """Get full queue with job details."""
        return self._get("/queue")

    # ── Workflow Execution ─────────────────────────────────────

    def queue_prompt(self, workflow: dict, extra_data: Optional[dict] = None) -> dict:
        """Queue a workflow for execution. Returns prompt_id."""
        data = {
            "prompt": workflow,
            "client_id": self.client_id,
        }
        if extra_data:
            data["extra_data"] = extra_data
        return self._post("/prompt", data)

    def get_history(self, prompt_id: Optional[str] = None, max_items: int = 20) -> dict:
        """Get execution history."""
        if prompt_id:
            return self._get(f"/history/{prompt_id}")
        return self._get(f"/history?max_items={max_items}")

    # ── Models & Resources ─────────────────────────────────────

    def get_object_info(self, node_type: Optional[str] = None) -> dict:
        """Get available node types and their configs."""
        if node_type:
            return self._get(f"/object_info/{node_type}")
        return self._get("/object_info")

    def get_models(self, model_type: str = "checkpoints") -> list:
        """Get available models by type."""
        info = self.get_object_info()
        loaders = {
            "checkpoints": "CheckpointLoaderSimple",
            "loras": "LoraLoader",
            "vaes": "VAELoader",
            "unets": "UNETLoader",
            "clip": "CLIPLoader",
            "clip_vision": "CLIPVisionLoader",
        }
        loader = loaders.get(model_type)
        if not loader or loader not in info:
            return []
        node_info = info[loader]
        inputs = node_info.get("input", {}).get("required", {})
        # Find the file input (usually first enum list)
        for key, val in inputs.items():
            if isinstance(val, list) and isinstance(val[0], list):
                return sorted(val[0])
        return []

    # ── Output Downloads ───────────────────────────────────────

    def get_image(self, filename: str, subfolder: str = "", folder_type: str = "output") -> bytes:
        """Download an output file."""
        params = urllib.parse.urlencode({
            "filename": filename,
            "subfolder": subfolder,
            "type": folder_type,
        })
        url = f"{self.host}/view?{params}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()

    def download_outputs(self, prompt_id: str, output_dir: str = ".") -> list:
        """Download all outputs for a completed prompt."""
        history = self.get_history(prompt_id)
        if prompt_id not in history:
            return []

        downloaded = []
        outputs = history[prompt_id].get("outputs", {})
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)

        for node_id, node_output in outputs.items():
            for output_type in ("images", "gifs", "videos"):
                for item in node_output.get(output_type, []):
                    filename = item["filename"]
                    subfolder = item.get("subfolder", "")
                    data = self.get_image(filename, subfolder)
                    save_path = out_path / filename
                    save_path.write_bytes(data)
                    downloaded.append(str(save_path))

        return downloaded

    # ── Workflow Helpers ───────────────────────────────────────

    @staticmethod
    def load_workflow(path: str) -> dict:
        """Load a workflow JSON file."""
        with open(path) as f:
            data = json.load(f)
        # Handle API format (just nodes) vs UI format (has "prompt" key)
        if "prompt" in data:
            return data["prompt"]
        return data

    @staticmethod
    def set_value(workflow: dict, node_title_or_id: str, field: str, value):
        """Set a value in the workflow by node title/ID and field name."""
        # Try direct ID first
        if node_title_or_id in workflow:
            workflow[node_title_or_id]["inputs"][field] = value
            return True

        # Search by class_type or _meta title
        for node_id, node in workflow.items():
            class_type = node.get("class_type", "")
            meta_title = node.get("_meta", {}).get("title", "")
            if node_title_or_id in (class_type, meta_title):
                node["inputs"][field] = value
                return True

        return False

    # ── Polling ────────────────────────────────────────────────

    def wait_for_completion(self, prompt_id: str, poll_interval: float = 2.0,
                            timeout: float = 0, callback=None) -> dict:
        """Poll until a prompt completes. Returns history entry."""
        start = time.time()
        while True:
            try:
                history = self.get_history(prompt_id)
                if prompt_id in history:
                    status = history[prompt_id].get("status", {})
                    if status.get("completed", False) or status.get("status_str") == "success":
                        return history[prompt_id]
                    if status.get("status_str") == "error":
                        return history[prompt_id]
            except Exception:
                pass

            if timeout > 0 and (time.time() - start) > timeout:
                raise TimeoutError(f"Prompt {prompt_id} did not complete within {timeout}s")

            if callback:
                # Check queue position
                try:
                    queue = self.get_queue()
                    running = len(queue.get("queue_running", []))
                    pending = len(queue.get("queue_pending", []))
                    callback(running, pending)
                except Exception:
                    pass

            time.sleep(poll_interval)
