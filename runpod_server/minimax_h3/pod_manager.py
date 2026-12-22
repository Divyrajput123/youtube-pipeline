"""RunPod Pod Manager — start, stop, and query MiniMax H3 ComfyUI pods.

Provides utility functions to manage the lifecycle of a RunPod GPU Pod
running ComfyUI with MiniMax H3. The pod ID is stored in env var
RUNPOD_H3_POD_ID. The pod is started before batch generation and stopped
after to avoid idle charges.

Usage:
    # Start the pod and wait for ComfyUI to be ready
    python pod_manager.py start

    # Check if the pod is running and ComfyUI is responsive
    python pod_manager.py status

    # Stop the pod (saves money when not generating)
    python pod_manager.py stop

Environment variables:
    RUNPOD_API_KEY      - Your RunPod API key
    RUNPOD_H3_POD_ID   - The Pod ID for the MiniMax H3 ComfyUI pod
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid

import httpx

logger = logging.getLogger(__name__)

_RUNPOD_API_BASE = "https://api.runpod.io/graphql"
_API_KEY = os.environ.get("RUNPOD_API_KEY", "")
_POD_ID = os.environ.get("RUNPOD_H3_POD_ID", "")

# Timeout for waiting for pod to be ready (10 minutes)
_START_TIMEOUT_S = 600
_POLL_INTERVAL_S = 10


def _graphql(query: str, variables: dict | None = None) -> dict:
    """Execute a GraphQL query against the RunPod API."""
    headers = {"Authorization": f"Bearer {_API_KEY}"}
    payload = {"query": query}
    if variables:
        payload["variables"] = variables

    resp = httpx.post(_RUNPOD_API_BASE, json=payload, headers=headers, timeout=30.0)
    resp.raise_for_status()
    data = resp.json()

    if "errors" in data:
        raise RuntimeError(f"RunPod API error: {data['errors']}")
    return data.get("data", {})


def get_pod_status() -> dict:
    """Get current pod status and runtime info."""
    query = """
    query Pod($podId: String!) {
        pod(input: { podId: $podId }) {
            id
            name
            desiredStatus
            runtime {
                uptimeInSeconds
                ports {
                    ip
                    isIpPublic
                    privatePort
                    publicPort
                    type
                }
            }
        }
    }
    """
    result = _graphql(query, {"podId": _POD_ID})
    return result.get("pod", {})


def get_pod_url() -> str | None:
    """Get the public URL for the ComfyUI API on the running pod.

    RunPod exposes pods via proxy URLs like:
        https://{POD_ID}-{PORT}.proxy.runpod.net

    ComfyUI runs on port 8188 by default.
    """
    pod = get_pod_status()
    if not pod or pod.get("desiredStatus") != "RUNNING":
        return None

    # RunPod proxy URL format
    return f"https://{_POD_ID}-8188.proxy.runpod.net"


def start_pod() -> str:
    """Start the pod and wait for ComfyUI to be ready.

    Retries with exponential backoff if GPU is unavailable (up to 30 minutes).
    This handles the common case where community cloud GPUs are temporarily
    out of capacity but become available within a few minutes.

    Returns:
        The ComfyUI API URL once ready.

    Raises:
        RuntimeError: If the pod fails to start after all retries.
    """
    logger.info("Starting pod %s...", _POD_ID)

    query = """
    mutation ResumePod($podId: String!) {
        podResume(input: { podId: $podId }) {
            id
            desiredStatus
        }
    }
    """

    # Retry resume if GPU not available — up to 30 minutes total.
    # Backoff: 60s, 90s, 135s, 202s, 300s, 300s, 300s, 300s, 300s, 300s
    # Total wait across 10 retries: ~2,392s (~40 min) — well within 30 min budget.
    max_resume_attempts = 10
    resume_delay_base = 60  # seconds

    for attempt in range(1, max_resume_attempts + 1):
        try:
            result = _graphql(query, {"podId": _POD_ID})
            logger.info("Pod resume requested (attempt %d): %s", attempt, result)
            break  # Success — move on to waiting for ComfyUI to be ready
        except RuntimeError as exc:
            error_msg = str(exc).lower()
            is_capacity_error = (
                "not enough free gpu" in error_msg
                or "capacity" in error_msg
                or "no available" in error_msg
                or "insufficient" in error_msg
            )
            if is_capacity_error and attempt < max_resume_attempts:
                wait_time = min(resume_delay_base * (1.5 ** (attempt - 1)), 300)
                logger.warning(
                    "GPU not available (attempt %d/%d) — retrying in %.0fs...",
                    attempt, max_resume_attempts, wait_time,
                )
                time.sleep(wait_time)
            elif is_capacity_error:
                raise RuntimeError(
                    f"GPU not available after {max_resume_attempts} attempts (~30 min). "
                    "Check RunPod dashboard for host availability. "
                    f"Last error: {exc}"
                ) from exc
            else:
                raise  # Non-capacity error — fail immediately

    # Wait for pod to be running and ComfyUI to respond
    comfyui_url = f"https://{_POD_ID}-8188.proxy.runpod.net"
    start_time = time.time()

    while time.time() - start_time < _START_TIMEOUT_S:
        time.sleep(_POLL_INTERVAL_S)

        # Check pod status
        pod = get_pod_status()
        status = pod.get("desiredStatus", "UNKNOWN")
        logger.info("Pod status: %s (%.0fs elapsed)", status, time.time() - start_time)

        if status != "RUNNING":
            continue

        # Pod is running — check if ComfyUI is responding
        try:
            resp = httpx.get(f"{comfyui_url}/system_stats", timeout=10.0)
            comfy_ready = resp.status_code == 200
        except Exception:
            comfy_ready = False  # Not ready yet
        if comfy_ready:
            logger.info("ComfyUI is ready at %s", comfyui_url)
            cleanup_h3_workspace()
            _wait_for_comfyui(comfyui_url)
            return comfyui_url

    raise RuntimeError(
        f"Pod {_POD_ID} failed to start within {_START_TIMEOUT_S}s"
    )


def stop_pod() -> None:
    """Stop the pod to save money."""
    logger.info("Stopping pod %s...", _POD_ID)

    query = """
    mutation StopPod($podId: String!) {
        podStop(input: { podId: $podId }) {
            id
            desiredStatus
        }
    }
    """
    result = _graphql(query, {"podId": _POD_ID})
    logger.info("Pod stop requested: %s", result)


def _jupyter_base_url() -> str:
    return f"https://{_POD_ID}-8888.proxy.runpod.net"


def _jupyter_execute(code: str, timeout_s: float = 180.0) -> str:
    """Run Python on the pod through the template Jupyter server.

    ComfyUI writes clips onto the network volume at /workspace. Jupyter is the
    available remote shell on this template, and it is required to delete those
    files: the Contents API moves deletes into .Trash on the same volume.
    """
    try:
        from websocket import create_connection
    except ImportError as exc:
        raise RuntimeError(
            "websocket-client is required to clean MiniMax H3 pod disk space"
        ) from exc

    base = _jupyter_base_url()
    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        client.get(f"{base}/lab")
        xsrf = client.cookies.get("_xsrf")
        headers = {"X-XSRFToken": xsrf} if xsrf else {}
        kernels = client.get(f"{base}/api/kernels").json()
        created = False
        if kernels:
            kernel_id = kernels[0]["id"]
        else:
            resp = client.post(f"{base}/api/kernels", json={"name": "python3"}, headers=headers)
            resp.raise_for_status()
            kernel_id = resp.json()["id"]
            created = True
        cookie_header = "; ".join(f"{k}={v}" for k, v in client.cookies.items())

    ws_url = f"wss://{_POD_ID}-8888.proxy.runpod.net/api/kernels/{kernel_id}/channels"
    ws = create_connection(
        ws_url,
        timeout=timeout_s,
        cookie=cookie_header,
        header=[f"X-XSRFToken: {xsrf}"] if xsrf else None,
    )
    session = uuid.uuid4().hex
    msg_id = uuid.uuid4().hex
    try:
        ws.send(json.dumps({
            "header": {
                "msg_id": msg_id,
                "username": "pipeline",
                "session": session,
                "msg_type": "execute_request",
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "content": {
                "code": code,
                "silent": False,
                "store_history": False,
                "user_expressions": {},
                "allow_stdin": False,
                "stop_on_error": True,
            },
            "channel": "shell",
        }))
        outputs: list[str] = []
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            data = json.loads(ws.recv())
            if (data.get("parent_header") or {}).get("msg_id") != msg_id:
                continue
            msg_type = data.get("msg_type")
            content = data.get("content") or {}
            if msg_type == "stream":
                outputs.append(content.get("text", ""))
            elif msg_type == "error":
                raise RuntimeError("\n".join(content.get("traceback") or [str(content.get("evalue"))]))
            elif msg_type == "execute_reply":
                if content.get("status") == "error":
                    raise RuntimeError(str(content.get("evalue") or "Jupyter execute failed"))
                break
        else:
            raise RuntimeError("Jupyter execute timed out")
        return "".join(outputs)
    finally:
        ws.close()
        if created:
            try:
                with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                    client.get(f"{base}/lab")
                    xsrf = client.cookies.get("_xsrf")
                    headers = {"X-XSRFToken": xsrf} if xsrf else {}
                    client.delete(f"{base}/api/kernels/{kernel_id}", headers=headers)
            except Exception:
                pass


def _wait_for_comfyui(comfyui_url: str, timeout_s: float = 180.0) -> None:
    """Wait until ComfyUI answers after a cleanup restart."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{comfyui_url}/system_stats", timeout=10.0)
            if resp.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(3)
    raise RuntimeError(f"ComfyUI did not recover at {comfyui_url} after cleanup")


def cleanup_h3_workspace() -> None:
    """Delete leftover pipeline clips and keep ComfyUI logs off the volume.

    MiniMax H3 SaveVideo writes every clip to /workspace/ComfyUI/output/video.
    The pipeline downloads the MP4 and never removed the pod copy, so thousands
    of clips filled the 150 GB network volume. ComfyUI also sends stdout/stderr
    to a log on that volume; once the quota is hit, tqdm cannot flush and every
    sample fails with OSError: [Errno 122] Disk quota exceeded.
    """
    if not _POD_ID:
        return
    code = r'''
import glob, os, subprocess, time
removed = 0
bytes_removed = 0
patterns = [
    "/workspace/ComfyUI/output/video/h3_pipeline_*.mp4",
    "/workspace/ComfyUI/output/h3_pipeline_*.mp4",
    "/workspace/ComfyUI/output/**/h3_pipeline_*.mp4",
]
seen = set()
for pattern in patterns:
    for path in glob.glob(pattern, recursive=True):
        if path in seen or not os.path.isfile(path):
            continue
        seen.add(path)
        size = os.path.getsize(path)
        os.remove(path)
        removed += 1
        bytes_removed += size

probe = "/workspace/.pipeline_quota_probe"
with open(probe, "w") as fh:
    fh.write("ok")
os.remove(probe)

# Keep progress-bar writes off the network volume. Container disk is large
# and empty; the volume is almost full of model weights.
need_restart = True
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode()
    except Exception:
        continue
    if "/ComfyUI/main.py" not in cmd:
        continue
    try:
        dest = os.readlink(f"/proc/{pid}/fd/2")
    except Exception:
        dest = ""
    if dest.startswith("/tmp/") and "(deleted)" not in dest:
        need_restart = False
    break

if need_restart:
    subprocess.call(["pkill", "-f", "/ComfyUI/main.py"])
    time.sleep(3)
    log = open("/tmp/comfyui_pipeline.log", "ab")
    subprocess.Popen(
        [
            "python3", "/ComfyUI/main.py", "--listen",
            "--enable-cors-header", "*",
            "--use-sage-attention",
            "--extra-model-paths-config", "/ComfyUI/extra_model_paths.yaml",
            "--disable-dynamic-vram",
        ],
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
print(f"removed={removed} bytes={bytes_removed} restarted={need_restart}")
'''
    try:
        output = _jupyter_execute(code, timeout_s=180.0).strip()
        logger.info("H3 workspace cleanup: %s", output or "done")
    except Exception as exc:
        raise RuntimeError(
            "MiniMax H3 pod cleanup failed. The network volume may be full, "
            f"or Jupyter on the pod is unreachable: {exc}"
        ) from exc


def delete_h3_output(filename: str, subfolder: str = "") -> None:
    """Delete one downloaded ComfyUI output file from the network volume."""
    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        logger.warning("Refusing to delete unsafe H3 output filename %r", filename)
        return
    if subfolder and (".." in subfolder or subfolder.startswith("/") or "\\" in subfolder):
        logger.warning("Refusing to delete unsafe H3 output subfolder %r", subfolder)
        return
    rel = f"{subfolder.strip('/')}/{filename}" if subfolder else filename
    path = f"/workspace/ComfyUI/output/{rel}"
    code = (
        "import os\n"
        f"path = {path!r}\n"
        "if os.path.isfile(path):\n"
        "    os.remove(path)\n"
        "    print('deleted', path)\n"
        "else:\n"
        "    print('missing', path)\n"
    )
    try:
        output = _jupyter_execute(code, timeout_s=60.0).strip()
        logger.info("H3 output cleanup: %s", output)
    except Exception as exc:
        logger.warning("Could not delete H3 output %s: %s", path, exc)


def is_ready() -> bool:
    """Check if the pod is running and ComfyUI is responsive."""
    url = get_pod_url()
    if not url:
        return False
    try:
        resp = httpx.get(f"{url}/system_stats", timeout=10.0)
        return resp.status_code == 200
    except Exception:
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if not _API_KEY:
        print("ERROR: RUNPOD_API_KEY not set")
        sys.exit(1)
    if not _POD_ID:
        print("ERROR: RUNPOD_H3_POD_ID not set")
        sys.exit(1)

    if len(sys.argv) < 2:
        print("Usage: python pod_manager.py [start|stop|status]")
        sys.exit(1)

    cmd = sys.argv[1].lower()

    if cmd == "start":
        url = start_pod()
        print(f"ComfyUI ready at: {url}")
    elif cmd == "stop":
        stop_pod()
        print("Pod stopped.")
    elif cmd == "status":
        pod = get_pod_status()
        print(f"Pod: {pod.get('name', 'unknown')}")
        print(f"Status: {pod.get('desiredStatus', 'unknown')}")
        print(f"URL: {get_pod_url() or 'not running'}")
        print(f"Ready: {is_ready()}")
    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()
