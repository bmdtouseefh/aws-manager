#!/usr/bin/env python3
"""
FastAPI backend for managing EC2 AI model deployments.

Endpoints:
  POST /deploy/up      - Launch instance (terraform apply)
  POST /deploy/down    - Teardown instance (terraform destroy)
  GET  /deploy/status  - Current instance status
  GET  /cost/current   - Running cost
  GET  /cost/monthly   - Total cost this month
  GET  /cost/history   - All tracked instances
"""

import json
import os
import signal
import subprocess
from pathlib import Path
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).parent / ".env")
except ImportError:
    pass

CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get("CORS_ORIGINS", "").split(",")
    if o.strip()
]

app = FastAPI(title="AWS Model Deployer", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)

PROJECT_DIR = Path(__file__).parent
TRACKER_FILE = PROJECT_DIR / ".spot-tracker.json"
TFSTATE_FILE = PROJECT_DIR / "terraform.tfstate"
TUNNEL_PID_FILE = PROJECT_DIR / ".ssh-tunnel.pid"
DEPLOYED_CFG_FILE = PROJECT_DIR / ".deployed-config.json"

# Runtime configuration (override with environment variables)
AWS_REGION = os.environ.get("AWS_REGION", "us-east-2")
SSH_KEY = os.path.expanduser(os.environ.get("SSH_KEY_PATH", "~/.ssh/id_rsa"))
VM_SSH_CONFIG_HOST = os.environ.get("VM_SSH_HOST", "vm")
REMOTE_MODELS_FILE = os.environ.get("REMOTE_MODELS_FILE", "")
APP_HOST = os.environ.get("APP_HOST", "127.0.0.1")
APP_PORT = int(os.environ.get("APP_PORT", "8765"))


def get_local_ip() -> str:
    """Auto-detect the local LAN IP address."""
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def run_cmd(cmd: list[str], timeout: int = 600) -> tuple[str, str, int]:
    """Run a shell command and return (stdout, stderr, returncode)."""
    result = subprocess.run(
        cmd,
        cwd=PROJECT_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return result.stdout, result.stderr, result.returncode


def get_tfstate():
    """Parse terraform.tfstate for current instance info."""
    if not TFSTATE_FILE.exists():
        return None
    state = json.loads(TFSTATE_FILE.read_text())
    for res in state.get("resources", []):
        if res.get("type") == "aws_instance":
            for inst in res.get("instances", []):
                attrs = inst.get("attributes", {})
                if attrs.get("id"):
                    return attrs
    return None


# ─────────────────────────────────────────────
# SSH Tunnel Management
# ─────────────────────────────────────────────

def _read_pid() -> int | None:
    """Read stored tunnel PID or return None."""
    if not TUNNEL_PID_FILE.exists():
        return None
    try:
        return int(TUNNEL_PID_FILE.read_text().strip())
    except (ValueError, PermissionError):
        TUNNEL_PID_FILE.unlink(missing_ok=True)
        return None

def _write_pid(pid: int):
    """Store tunnel PID for later management."""
    TUNNEL_PID_FILE.write_text(str(pid))

def _is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is still running."""
    try:
        os.kill(pid, 0)  # signal 0 = existence check
        return True
    except (OSError, ProcessLookupError):
        return False

def start_ssh_tunnel(public_ip: str) -> bool:
    """Start an SSH tunnel: local 8080 -> remote localhost:8080.
    Returns True if started, False if already running."""
    existing_pid = _read_pid()
    if existing_pid and _is_pid_alive(existing_pid):
        print(f"SSH tunnel already running (PID {existing_pid})")
        return False

    # Clean up stale PID file
    if existing_pid:
        TUNNEL_PID_FILE.unlink(missing_ok=True)

    cmd = [
        "ssh",
        "-i", SSH_KEY,
        "-N",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=no",
        "-L",
        "*:8080:localhost:8080",  # bind all interfaces for mobile access
        f"ubuntu@{public_ip}",
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # detach from our process group
        )
        _write_pid(proc.pid)
        print(f"SSH tunnel started (PID {proc.pid}) -> {public_ip}")
        return True
    except Exception as e:
        print(f"Failed to start SSH tunnel: {e}")
        return False

def stop_ssh_tunnel() -> bool:
    """Stop the SSH tunnel. Returns True if killed, False if not running."""
    pid = _read_pid()
    if not pid or not _is_pid_alive(pid):
        if pid:
            TUNNEL_PID_FILE.unlink(missing_ok=True)
            print("SSH tunnel PID file was stale, cleaned up.")
        else:
            print("No SSH tunnel running.")
        return False

    try:
        os.kill(pid, signal.SIGTERM)
        # Wait up to 3 seconds for graceful shutdown
        import time
        for _ in range(30):
            if not _is_pid_alive(pid):
                break
            time.sleep(0.1)
        # Force kill if still alive
        if _is_pid_alive(pid):
            os.kill(pid, signal.SIGKILL)
        TUNNEL_PID_FILE.unlink(missing_ok=True)
        print(f"SSH tunnel stopped (PID {pid})")
        return True
    except Exception as e:
        print(f"Error stopping SSH tunnel: {e}")
        TUNNEL_PID_FILE.unlink(missing_ok=True)
        return False

def is_tunnel_alive() -> bool:
    """Check if the SSH tunnel is currently running."""
    pid = _read_pid()
    return pid is not None and _is_pid_alive(pid)


def update_remote_models_json(public_ip: str) -> bool:
    """Update models.json on the local VM to point to the local PC IP.
    The sed command runs on the local VM, not on EC2.
    public_ip is logged for reference but the command targets the local VM."""
    if not REMOTE_MODELS_FILE:
        print("REMOTE_MODELS_FILE not configured; skipping models.json sync.")
        return False
    local_ip = get_local_ip()
    # Run sed on the local VM via the SSH config host
    cmd = [
        "ssh", VM_SSH_CONFIG_HOST,
        "-o", "StrictHostKeyChecking=no",
        "sed", "-i", "-E",
        f"s/192\\.168\\.[0-9]+\\.[0-9]+/{local_ip}/g",
        REMOTE_MODELS_FILE,
    ]
    print(f"Running sed on local VM ({VM_SSH_CONFIG_HOST}) to set local IP to {local_ip}")
    result = subprocess.run(
        cmd,
        cwd=PROJECT_DIR,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 0:
        print(f"Successfully updated models.json on local VM (EC2 IP: {public_ip})")
        return True
    else:
        print(f"Failed to update models.json on local VM: {result.stderr.strip()}")
        return False


class DeployRequest(BaseModel):
    model_key: str = "qwen3.6-27b"
    instance_type: str = "g6.xlarge"


MODELS_FILE = PROJECT_DIR / "models.json"
INSTANCE_TYPES = ["g6.xlarge", "g6.2xlarge", "g6.4xlarge", "g6.8xlarge", "g6e.xlarge", "g5.xlarge", "g5.2xlarge", "g5.4xlarge", "g5.12xlarge"]


def load_models():
    """Load model presets from models.json."""
    if MODELS_FILE.exists():
        return json.loads(MODELS_FILE.read_text())
    return {}


def _save_deployed_cfg(model_key, instance_type):
    with open(DEPLOYED_CFG_FILE, "w") as f:
        json.dump({"model_key": model_key, "instance_type": instance_type}, f)

def _load_deployed_cfg():
    if DEPLOYED_CFG_FILE.exists():
        return json.loads(DEPLOYED_CFG_FILE.read_text())
    return {}

def _clear_deployed_cfg():
    DEPLOYED_CFG_FILE.unlink(missing_ok=True)


def load_tracker():
    if TRACKER_FILE.exists():
        return json.loads(TRACKER_FILE.read_text())
    return {"instances": []}


@app.get("/models")
def list_models():
    """Get available model presets and instance types."""
    return {
        "models": load_models(),
        "instance_types": INSTANCE_TYPES,
    }


@app.post("/deploy/up")
def deploy_up(req: DeployRequest):
    """Launch the EC2 instance with terraform apply.
    Body: {"model_key": "qwen3.6-27b", "instance_type": "g6.xlarge"}"""
    model_key = req.model_key
    instance_type = req.instance_type
    models = load_models()
    if model_key not in models:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown model key '{model_key}'. Available: {list(models.keys())}"
        )
    preset = models[model_key]

    # Check if already running
    tf_attrs = get_tfstate()
    if tf_attrs and tf_attrs.get("id"):
        # Verify with AWS
        _, _, rc = run_cmd([
            "aws", "ec2", "describe-instances",
            "--instance-ids", tf_attrs["id"],
            "--region", AWS_REGION,
            "--query", "Reservations[0].Instances[0].State.Name",
            "--output", "text",
        ])
        if rc == 0:
            return {"status": "already_running", "instance_id": tf_attrs["id"], "message": "Instance already running"}

    # Build terraform -var args
    tf_vars = [
        "terraform", "apply", "-auto-approve",
        "-var", f"instance_type={instance_type}",
        "-var", f"model_repo={preset['repo']}",
        "-var", f"model_file_pattern={preset['file_pattern']}",
        "-var", f"model_filename={preset['filename']}",
        "-var", f"context_length={preset['context_length']}",
        "-var", f"gpu_layers={preset['gpu_layers']}",
    ]
    print(f"Deploying with model={model_key} type={instance_type}")

    stdout, stderr, rc = run_cmd(tf_vars)
    if rc != 0:
        raise HTTPException(status_code=500, detail=f"terraform apply failed: {stderr}")

    # Remember deployed config
    _save_deployed_cfg(model_key, instance_type)

    # Start spot tracker
    stdout2, stderr2, rc2 = run_cmd(["python3", "spot-tracker.py", "start"])
    if rc2 != 0:
        print(f"Warning: spot-tracker start failed: {stderr2}")

    tf_attrs = get_tfstate()
    public_ip = tf_attrs.get("public_ip", "") if tf_attrs else ""

    # Start SSH tunnel for local access
    tunnel_started = False
    tunnel_updated = False
    if public_ip:
        tunnel_started = start_ssh_tunnel(public_ip)
        # After tunnel is up, update remote models.json to point to local PC IP
        if tunnel_started:
            tunnel_updated = update_remote_models_json(public_ip)
    else:
        print("Warning: No public IP available to start SSH tunnel")

    return {
        "status": "deployed",
        "instance_id": tf_attrs.get("id", "") if tf_attrs else "",
        "instance_type": tf_attrs.get("instance_type", "") if tf_attrs else "",
        "model_key": model_key,
        "public_ip": public_ip,
        "tunnel_started": tunnel_started,
        "tunnel_updated": tunnel_updated,
        "message": f"Deployed {model_key} on {instance_type}",
    }


@app.post("/deploy/down")
def deploy_down():
    """Teardown the EC2 instance with terraform destroy."""
    # Stop SSH tunnel first
    stop_ssh_tunnel()

    # Clear deployed config
    _clear_deployed_cfg()

    stdout, stderr, rc = run_cmd(["python3", "spot-tracker.py", "stop"])
    if rc != 0:
        print(f"Warning: spot-tracker stop failed: {stderr}")

    stdout2, stderr2, rc2 = run_cmd(["terraform", "destroy", "-auto-approve"])
    if rc2 != 0:
        raise HTTPException(status_code=500, detail=f"terraform destroy failed: {stderr2}")

    return {"status": "destroyed", "message": "Instance destroyed successfully"}


@app.get("/deploy/status")
def deploy_status():
    """Get current deployment status."""
    tf_attrs = get_tfstate()
    tracker = load_tracker()

    active_record = None
    for rec in reversed(tracker.get("instances", [])):
        if rec.get("stop_time") is None:
            active_record = rec
            break

    if not tf_attrs or not tf_attrs.get("id"):
        return {
            "status": "stopped",
            "instance_id": None,
            "public_ip": None,
            "server_url": None,
            "instance_type": None,
            "running": False,
        }

    # Check AWS state
    stdout, _, rc = run_cmd([
        "aws", "ec2", "describe-instances",
        "--instance-ids", tf_attrs["id"],
        "--region", AWS_REGION,
        "--query", "Reservations[0].Instances[0].State.Name",
        "--output", "text",
    ])

    aws_state = stdout.strip() if rc == 0 else "unknown"
    is_running = aws_state in ("running", "pending")

    public_ip = tf_attrs.get("public_ip", "")
    tunnel_running = is_tunnel_alive()

    # Local LAN URL (accessible from mobile on same network)
    local_url = None
    if tunnel_running:
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 1))
            local_ip = s.getsockname()[0]
            s.close()
            local_url = f"http://{local_ip}:8080"
        except Exception:
            local_url = "http://localhost:8080"

    deployed_cfg = _load_deployed_cfg()

    return {
        "status": aws_state,
        "instance_id": tf_attrs.get("id"),
        "model_key": deployed_cfg.get("model_key"),
        "public_ip": public_ip,
        "server_url": local_url,  # local tunnel URL (not public IP)
        "tunnel_running": tunnel_running,
        "instance_type": tf_attrs.get("instance_type"),
        "running": is_running,
        "active_record": active_record,
    }


@app.get("/cost/current")
def cost_current():
    """Get current running cost."""
    stdout, stderr, rc = run_cmd(["python3", "spot-tracker.py", "cost"])
    if rc != 0:
        return {"status": "no_data", "message": stderr.strip()}
    return {"status": "ok", "output": stdout.strip()}


@app.get("/cost/monthly")
def cost_monthly():
    """Calculate total cost for the current month from tracked instances."""
    from datetime import datetime as dt

    tracker = load_tracker()
    now = dt.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    total_spot = 0.0
    total_ebs = 0.0
    instances_this_month = 0
    breakdown = []

    for rec in tracker.get("instances", []):
        launch_str = rec.get("launch_time", "")
        if not launch_str:
            continue
        try:
            launch_time = dt.fromisoformat(launch_str.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue

        if launch_time < month_start:
            continue

        stop_time_str = rec.get("stop_time")
        stop_time = dt.fromisoformat(stop_time_str.replace("Z", "+00:00")) if stop_time_str else now
        duration_h = (stop_time - launch_time).total_seconds() / 3600

        spot_price = rec.get("avg_spot_price") or 0
        spot_cost = duration_h * spot_price
        ebs_cost = duration_h * 45 * 0.08 / 730  # 45GB gp3 EBS
        total = spot_cost + ebs_cost

        total_spot += spot_cost
        total_ebs += ebs_cost
        instances_this_month += 1

        breakdown.append({
            "instance_id": rec.get("instance_id", ""),
            "instance_type": rec.get("instance_type", ""),
            "launch": launch_str,
            "stop": stop_time_str or "running",
            "hours": round(duration_h, 2),
            "spot_price_per_hr": spot_price,
            "spot_cost": round(spot_cost, 4),
            "ebs_cost": round(ebs_cost, 4),
            "total": round(total, 4),
        })

    return {
        "status": "ok",
        "month": now.strftime("%Y-%m"),
        "instances_count": instances_this_month,
        "total_spot_cost": round(total_spot, 4),
        "total_ebs_cost": round(total_ebs, 4),
        "grand_total": round(total_spot + total_ebs, 4),
        "breakdown": breakdown,
    }


@app.get("/cost/history")
def cost_history():
    """Get all tracked instance history."""
    stdout, stderr, rc = run_cmd(["python3", "spot-tracker.py", "history"])
    if rc != 0:
        return {"status": "no_data", "message": stderr.strip()}
    return {"status": "ok", "output": stdout.strip()}


@app.get("/", response_class=HTMLResponse)
def index():
    """Serve the mobile-friendly web UI."""
    return HTMLResponse(content=INDEX_HTML)


# ─────────────────────────────────────────────
# Mobile-first PWA HTML UI
# ─────────────────────────────────────────────
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<title>Model Deployer</title>
<style>
  :root {
    --bg: #0a0a0f;
    --card: #141420;
    --card-hover: #1a1a2e;
    --border: #2a2a40;
    --green: #22c55e;
    --green-dim: #166534;
    --red: #ef4444;
    --red-dim: #7f1d1d;
    --yellow: #eab308;
    --yellow-dim: #713f12;
    --blue: #3b82f6;
    --blue-dim: #1e3a5f;
    --text: #e4e4e7;
    --text-dim: #71717a;
    --accent: #8b5cf6;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100dvh;
    padding: 16px;
    padding-bottom: 100px;
  }
  .header {
    text-align: center;
    padding: 20px 0 8px;
  }
  .header h1 {
    font-size: 1.5rem;
    font-weight: 700;
    letter-spacing: -0.5px;
    background: linear-gradient(135deg, var(--accent), var(--blue));
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
    background-clip: text;
  }
  .header p {
    color: var(--text-dim);
    font-size: 0.8rem;
    margin-top: 4px;
  }
  .status-bar {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    padding: 12px 16px;
    margin: 16px 0;
    border-radius: 12px;
    font-size: 0.85rem;
    font-weight: 600;
    transition: all 0.3s;
  }
  .status-bar.running {
    background: var(--green-dim);
    color: var(--green);
    border: 1px solid var(--green);
  }
  .status-bar.stopped {
    background: var(--red-dim);
    color: var(--red);
    border: 1px solid var(--red);
  }
  .status-bar.deploying {
    background: var(--yellow-dim);
    color: var(--yellow);
    border: 1px solid var(--yellow);
  }
  .status-dot {
    width: 8px; height: 8px; border-radius: 50%;
    display: inline-block;
    animation: pulse 2s infinite;
  }
  .running .status-dot { background: var(--green); }
  .stopped .status-dot { background: var(--red); animation: none; }
  .deploying .status-dot { background: var(--yellow); }
  @keyframes pulse {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.5; transform: scale(1.2); }
  }
  .actions {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
    margin: 16px 0;
  }
  .selectors {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
    margin: 16px 0;
  }
  .select-wrap {
    position: relative;
  }
  .select-wrap label {
    display: block;
    font-size: 0.65rem;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: var(--text-dim);
    margin-bottom: 4px;
  }
  .select-wrap select {
    width: 100%;
    padding: 10px 12px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--card);
    color: var(--text);
    font-size: 0.85rem;
    font-family: inherit;
    appearance: none;
    cursor: pointer;
  }
  .select-wrap select:focus {
    border-color: var(--accent);
    outline: none;
  }
  .select-wrap::after {
    content: '▾';
    position: absolute;
    right: 12px;
    bottom: 10px;
    color: var(--text-dim);
    pointer-events: none;
    font-size: 0.9rem;
  }
  .btn {
    padding: 18px 16px;
    border: none;
    border-radius: 14px;
    font-size: 1rem;
    font-weight: 700;
    cursor: pointer;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 6px;
    transition: all 0.2s;
    position: relative;
    overflow: hidden;
  }
  .btn:active { transform: scale(0.97); }
  .btn:disabled { opacity: 0.4; cursor: not-allowed; transform: none; }
  .btn-deploy {
    background: linear-gradient(135deg, var(--green), #16a34a);
    color: #fff;
  }
  .btn-deploy:disabled { background: var(--green-dim); }
  .btn-destroy {
    background: linear-gradient(135deg, var(--red), #dc2626);
    color: #fff;
  }
  .btn-destroy:disabled { background: var(--red-dim); }
  .btn-icon { font-size: 1.6rem; }
  .btn-label { font-size: 0.75rem; opacity: 0.8; font-weight: 500; }
  .spinner {
    display: none;
    width: 20px; height: 20px;
    border: 2px solid rgba(255,255,255,0.3);
    border-top-color: #fff;
    border-radius: 50%;
    animation: spin 0.6s linear infinite;
  }
  .btn.loading .spinner { display: block; }
  .btn.loading .btn-icon, .btn.loading .btn-label { display: none; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .info-card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 16px;
    margin: 12px 0;
  }
  .info-card h3 {
    font-size: 0.75rem;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: var(--text-dim);
    margin-bottom: 10px;
  }
  .info-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 6px 0;
    border-bottom: 1px solid var(--border);
    font-size: 0.85rem;
  }
  .info-row:last-child { border-bottom: none; }
  .info-label { color: var(--text-dim); }
  .info-value { color: var(--text); font-family: 'SF Mono', 'Fira Code', monospace; font-size: 0.8rem; }
  .info-value.copyable {
    cursor: pointer;
    color: var(--blue);
  }
  .server-url {
    color: var(--blue);
    text-decoration: none;
    word-break: break-all;
  }
  .cost-display {
    text-align: center;
    padding: 16px 0;
  }
  .cost-amount {
    font-size: 2rem;
    font-weight: 800;
    color: var(--accent);
    font-family: 'SF Mono', 'Fira Code', monospace;
  }
  .cost-label {
    font-size: 0.75rem;
    color: var(--text-dim);
    margin-top: 4px;
  }
  .history-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.75rem;
  }
  .history-table th {
    text-align: left;
    color: var(--text-dim);
    font-weight: 600;
    padding: 8px 6px;
    border-bottom: 1px solid var(--border);
    text-transform: uppercase;
    font-size: 0.65rem;
    letter-spacing: 0.5px;
  }
  .history-table td {
    padding: 8px 6px;
    border-bottom: 1px solid var(--border);
    color: var(--text);
    font-family: 'SF Mono', 'Fira Code', monospace;
    font-size: 0.7rem;
  }
  .log-area {
    background: #000;
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px;
    margin: 12px 0;
    max-height: 200px;
    overflow-y: auto;
    font-family: 'SF Mono', 'Fira Code', monospace;
    font-size: 0.7rem;
    line-height: 1.6;
    color: var(--text-dim);
    white-space: pre-wrap;
    word-break: break-all;
  }
  .tab-bar {
    display: flex;
    gap: 4px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 4px;
    margin: 16px 0;
  }
  .tab {
    flex: 1;
    padding: 10px 8px;
    border: none;
    border-radius: 8px;
    background: transparent;
    color: var(--text-dim);
    font-size: 0.8rem;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.2s;
  }
  .tab.active {
    background: var(--accent);
    color: #fff;
  }
  .tab-content { display: none; }
  .tab-content.active { display: block; }
  .toast {
    position: fixed;
    bottom: 20px;
    left: 50%;
    transform: translateX(-50%) translateY(100px);
    background: var(--card);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 12px 20px;
    border-radius: 12px;
    font-size: 0.85rem;
    z-index: 999;
    transition: transform 0.3s ease;
    white-space: nowrap;
  }
  .toast.show { transform: translateX(-50%) translateY(0); }
  .refresh-btn {
    position: fixed;
    bottom: 20px;
    right: 20px;
    width: 50px;
    height: 50px;
    border-radius: 50%;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    font-size: 1.3rem;
    cursor: pointer;
    z-index: 100;
    display: flex;
    align-items: center;
    justify-content: center;
    transition: all 0.2s;
  }
  .refresh-btn:active { transform: scale(0.9); }
  .refresh-btn.spinning { animation: spin 0.8s linear infinite; }
</style>
</head>
<body>

<div class="header">
  <h1>⚡ Model Deployer</h1>
  <p>EC2 Spot Instance Management</p>
</div>

<div id="statusBar" class="status-bar stopped">
  <span class="status-dot"></span>
  <span id="statusText">Checking...</span>
</div>

<div class="selectors">
  <div class="select-wrap">
    <label>Model</label>
    <select id="modelSelect"></select>
  </div>
  <div class="select-wrap">
    <label>Instance</label>
    <select id="typeSelect"></select>
  </div>
</div>

<div class="actions">
  <button id="deployBtn" class="btn btn-deploy" onclick="deployUp()">
    <span class="btn-icon">🚀</span>
    <span>Deploy</span>
    <span class="btn-label">Launch Instance</span>
    <div class="spinner"></div>
  </button>
  <button id="destroyBtn" class="btn btn-destroy" onclick="deployDown()" disabled>
    <span class="btn-icon">💥</span>
    <span>Destroy</span>
    <span class="btn-label">Tear Down</span>
    <div class="spinner"></div>
  </button>
</div>

<div class="tab-bar">
  <button class="tab active" onclick="switchTab('info')">📊 Info</button>
  <button class="tab" onclick="switchTab('cost')">💰 Running</button>
  <button class="tab" onclick="switchTab('monthly')">📅 Monthly</button>
  <button class="tab" onclick="switchTab('history')">📋 History</button>
</div>

<div id="info" class="tab-content active">
  <div class="info-card">
    <h3>Instance Details</h3>
    <div class="info-row">
      <span class="info-label">Model</span>
      <span class="info-value" id="modelKey">-</span>
    </div>
    <div class="info-row">
      <span class="info-label">Instance ID</span>
      <span class="info-value" id="instanceId">-</span>
    </div>
    <div class="info-row">
      <span class="info-label">Type</span>
      <span class="info-value" id="instanceType">-</span>
    </div>
    <div class="info-row">
      <span class="info-label">Public IP</span>
      <span class="info-value copyable" id="publicIp" onclick="copyText(this.textContent)">-</span>
    </div>
    <div class="info-row">
      <span class="info-label">Server</span>
      <span class="info-value">
        <a id="serverUrl" class="server-url" href="#" target="_blank" style="display:none">-</a>
        <span id="serverUrlNone" style="color:var(--text-dim)">-</span>
      </span>
    </div>
  </div>
</div>

<div id="cost" class="tab-content">
  <div class="info-card">
    <h3>Running Cost</h3>
    <div id="costContent" class="cost-display">
      <div class="cost-amount" id="costAmount">-</div>
      <div class="cost-label" id="costLabel">No active instance</div>
    </div>
    <div class="log-area" id="costLog" style="display:none"></div>
  </div>
</div>

<div id="monthly" class="tab-content">
  <div class="info-card">
    <h3>This Month</h3>
    <div class="cost-display">
      <div class="cost-amount" id="monthlyAmount">-</div>
      <div class="cost-label" id="monthlyLabel">Loading...</div>
    </div>
    <div id="monthlyBreakdown" style="margin-top:12px"></div>
  </div>
</div>

<div id="history" class="tab-content">
  <div class="info-card" style="overflow-x:auto;">
    <h3>Deployment History</h3>
    <table class="history-table">
      <thead>
        <tr>
          <th>ID</th>
          <th>Type</th>
          <th>Duration</th>
          <th>Cost</th>
        </tr>
      </thead>
      <tbody id="historyBody">
        <tr><td colspan="4" style="color:var(--text-dim);text-align:center;padding:20px">Loading...</td></tr>
      </tbody>
    </table>
  </div>
</div>

<div class="log-area" id="logArea" style="display:none"></div>

<div class="toast" id="toast"></div>
<button class="refresh-btn" id="refreshBtn" onclick="refresh()">↻</button>

<script>
let currentStatus = null;
let refreshInterval = null;
let modelsConfig = {};
let instanceTypes = [];

async function loadModels() {
  const data = await api('/models');
  if (!data) return;
  modelsConfig = data.models;
  instanceTypes = data.instance_types;

  const modelSel = document.getElementById('modelSelect');
  modelSel.innerHTML = Object.keys(modelsConfig).map(k =>
    '<option value="' + k + '">' + k + '</option>'
  ).join('');

  const typeSel = document.getElementById('typeSelect');
  typeSel.innerHTML = instanceTypes.map(t =>
    '<option value="' + t + '">' + t + '</option>'
  ).join('');
}

async function api(path, opts = {}) {
  try {
    const res = await fetch(path, opts);
    return await res.json();
  } catch (e) {
    showToast('⚠️ Connection error');
    return null;
  }
}

async function refresh() {
  const btn = document.getElementById('refreshBtn');
  btn.classList.add('spinning');

  const data = await api('/deploy/status');
  if (!data) { btn.classList.remove('spinning'); return; }
  currentStatus = data;

  const bar = document.getElementById('statusBar');
  const statusText = document.getElementById('statusText');
  bar.className = 'status-bar ' + (data.running ? 'running' : 'stopped');
  statusText.textContent = data.running ? 'Running' : 'Stopped';

  document.getElementById('deployBtn').disabled = data.running;
  document.getElementById('destroyBtn').disabled = !data.running;

  document.getElementById('modelKey').textContent = data.model_key || '-';
  document.getElementById('instanceId').textContent = data.instance_id || '-';
  document.getElementById('instanceType').textContent = data.instance_type || '-';
  document.getElementById('publicIp').textContent = data.public_ip || '-';

  const urlEl = document.getElementById('serverUrl');
  const noneEl = document.getElementById('serverUrlNone');
  if (data.server_url) {
    urlEl.href = data.server_url;
    urlEl.textContent = data.server_url;
    urlEl.style.display = 'inline';
    noneEl.style.display = 'none';
  } else {
    urlEl.style.display = 'none';
    noneEl.style.display = 'inline';
  }

  if (data.running) {
    const costData = await api('/cost/current');
    if (costData && costData.output) {
      const lines = costData.output.trim().split('\n');
      const totalLine = lines.find(l => l.includes('Total:'));
      if (totalLine) {
        document.getElementById('costAmount').textContent =
          '$' + totalLine.split('$').pop().trim().split(' ')[0];
      }
      document.getElementById('costLabel').textContent = 'Running cost';
      const log = document.getElementById('costLog');
      log.textContent = costData.output.trim();
      log.style.display = 'block';
    }
  }

  // Monthly cost
  const monthlyData = await api('/cost/monthly');
  if (monthlyData && monthlyData.status === 'ok') {
    document.getElementById('monthlyAmount').textContent =
      '$' + monthlyData.grand_total.toFixed(2);
    document.getElementById('monthlyLabel').textContent =
      monthlyData.instances_count + ' instance' +
      (monthlyData.instances_count !== 1 ? 's' : '') + ' · ' + monthlyData.month;
    const bd = document.getElementById('monthlyBreakdown');
    if (monthlyData.breakdown.length > 0) {
      bd.innerHTML = '<div style="overflow-x:auto"><table class="history-table">'
        + '<thead><tr><th>Instance</th><th>Hours</th><th>Spot</th><th>EBS</th><th>Total</th></tr></thead>'
        + '<tbody>'
        + monthlyData.breakdown.map(r =>
            '<tr><td>' + r.instance_id.substring(0,13) + '</td>'
            + '<td>' + r.hours + '</td>'
            + '<td>$' + r.spot_cost.toFixed(4) + '</td>'
            + '<td>$' + r.ebs_cost.toFixed(4) + '</td>'
            + '<td>$' + r.total.toFixed(4) + '</td></tr>'
          ).join('')
        + '</tbody></table></div>';
    } else {
      bd.innerHTML = '<div style="text-align:center;color:var(--text-dim);padding:16px;font-size:0.8rem">No deployments this month</div>';
    }
  }

  const histData = await api('/cost/history');
  if (histData && histData.output) {
    const lines = histData.output.trim().split('\n').slice(3); // skip header
    const tbody = document.getElementById('historyBody');
    if (lines.length === 0 || lines[0].includes('No instances')) {
      tbody.innerHTML = '<tr><td colspan="4" style="color:var(--text-dim);text-align:center;padding:20px">No history yet</td></tr>';
    } else {
      tbody.innerHTML = lines.map(line => {
        const parts = line.trim().split(/\s{2,}/);
        return '<tr><td>' + (parts[0]||'') + '</td><td>' + (parts[1]||'') + '</td><td>' + (parts[4]||'') + '</td><td>' + (parts[5]||'') + '</td></tr>';
      }).join('');
    }
  }

  btn.classList.remove('spinning');
}

async function deployUp() {
  const btn = document.getElementById('deployBtn');
  btn.classList.add('loading');
  btn.disabled = true;
  const modelKey = document.getElementById('modelSelect').value;
  const instanceType = document.getElementById('typeSelect').value;
  showToast('🚀 Deploying ' + modelKey + '...');

  const data = await api('/deploy/up', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({model_key: modelKey, instance_type: instanceType}),
  });
  btn.classList.remove('loading');

  if (data) {
    showToast('✅ ' + (data.message || 'Deployed!'));
    // Quick status update
    setTimeout(refresh, 2000);
  }
}

async function deployDown() {
  if (!confirm('Destroy the running instance?')) return;

  const btn = document.getElementById('destroyBtn');
  btn.classList.add('loading');
  btn.disabled = true;
  showToast('💥 Destroying instance...');

  const data = await api('/deploy/down', { method: 'POST' });
  btn.classList.remove('loading');

  if (data) {
    showToast('✅ ' + (data.message || 'Destroyed!'));
    setTimeout(refresh, 1000);
  }
}

function switchTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.tab-content').forEach(t => t.classList.remove('active'));
  document.getElementById(name).classList.add('active');
  event.target.classList.add('active');
}

function copyText(text) {
  navigator.clipboard.writeText(text).then(() => showToast('📋 Copied!'));
}

function showToast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(() => t.classList.remove('show'), 2500);
}

// Init
loadModels();
refresh();
refreshInterval = setInterval(refresh, 15000);
</script>
</body>
</html>"""

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=APP_HOST, port=APP_PORT)
