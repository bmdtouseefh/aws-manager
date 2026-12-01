# aws_manager

Deploy and tear down a GPU spot instance running [llama.cpp](https://github.com/ggml-org/llama.cpp) with a single command, and track what it costs.

Terraform provisions the instance, downloads a GGUF model from Hugging Face, pulls the llama.cpp CUDA server image, and starts serving on port 8080. A small FastAPI app wraps `terraform apply`/`destroy` behind a mobile-friendly web UI and an SSH tunnel, while a tracker records spot price and runtime so you can see the bill.

## How it works

1. `make up` (or the web UI) runs `terraform apply`, which requests a one-time GPU spot instance and uploads a `user_data` script.
2. On boot the script installs `uv`/`huggingface_hub`, downloads the selected GGUF (and optional multimodal projector) into the instance's NVMe disk, pulls the llama.cpp CUDA image, and serves it on port 8080.
3. `spot-tracker.py start` records the launch, instance type, and current spot price.
4. The web UI opens an SSH tunnel so `http://localhost:8080` (and your LAN IP) reaches the model, and can rewrite a remote `models.json` to point at this machine.
5. A CloudWatch alarm terminates the instance if CPU stays idle, and `make down` records the final cost before running `terraform destroy`.

## Layout

| File | Purpose |
| --- | --- |
| `main.tf` / `variables.tf` | EC2 spot instance, optional IAM/S3 access, security group, idle-termination alarm |
| `models.json` | Model presets (HF repo, filename, context length, GPU layers) |
| `Makefile` | `up` / `down` / `cost` / `history` / `web` shortcuts |
| `server.py` | FastAPI backend + web UI |
| `spot-tracker.py` | Records launches and estimates spot + EBS cost |

## Prerequisites

- [Terraform](https://developer.hashicorp.com/terraform/install) >= 1.5
- [AWS CLI](https://aws.amazon.com/cli/) configured with credentials (`aws configure` or env vars)
- An SSH key pair on your machine
- Python 3.10+ for the web UI
- NVIDIA GPU instance quota/availability in your target region
- Optionally, an S3 bucket if you want the instance to have bucket access (`enable_s3_access`); the default flow downloads models from Hugging Face and needs no bucket

## Setup

1. Install Python dependencies:

   ```bash
   pip install -r requirements.txt
   ```

2. Copy the config examples and edit them:

   ```bash
   cp terraform.tfvars.example terraform.tfvars
   cp .env.example .env
   ```

   In `terraform.tfvars`, review `region`, `ami`, the SSH key paths, and set `ssh_allowed_cidr` to your own IP. In `.env`, set `AWS_REGION` and `SSH_KEY_PATH` to match. See `variables.tf` for the full list of options, including `instance_type`, `ebs_volume_size`, `model_mmproj`, and `enable_s3_access`.

3. Initialize and deploy:

   ```bash
   terraform init
   make up
   ```

## Usage

```bash
make up        # terraform apply, start tracking
make down      # compute cost report, terraform destroy
make cost      # running cost for the active instance
make history   # past tracked instances
make web       # start the web UI (http://127.0.0.1:8765)
```

The web UI also starts an SSH tunnel so you can reach llama.cpp at port 8080 from your machine.

### HTTP API

All routes are served by `server.py` and are also used by the built-in UI:

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Mobile-friendly web UI |
| `GET` | `/models` | Available model presets (from `models.json`) and supported instance types |
| `POST` | `/deploy/up` | Launch an instance. Body: `{"model_key": "qwen3.6-27b", "instance_type": "g6e.xlarge"}` |
| `POST` | `/deploy/down` | Stop tracking, close the tunnel, and `terraform destroy` |
| `GET` | `/deploy/status` | Instance state, public IP, tunnel status, active cost record |
| `GET` | `/cost/current` | Running cost for the active instance |
| `GET` | `/cost/monthly` | Spot + EBS totals for the current month with a per-instance breakdown |
| `GET` | `/cost/history` | All tracked instances |

Example:

```bash
curl -X POST http://127.0.0.1:8765/deploy/up \
  -H 'Content-Type: application/json' \
  -d '{"model_key": "qwen3.6-27b", "instance_type": "g6e.xlarge"}'
```

## Configuration

`server.py` and `spot-tracker.py` load `.env` automatically and also read these variables from the environment:

| Variable | Default | Description |
| --- | --- | --- |
| `APP_HOST` | `127.0.0.1` | Web UI bind address |
| `APP_PORT` | `8765` | Web UI port |
| `AWS_REGION` | `us-east-2` | Region used for AWS CLI calls |
| `SSH_KEY_PATH` | `~/.ssh/id_rsa` | Private key used for the tunnel |
| `VM_SSH_HOST` | `vm` | SSH config host that points at your local VM |
| `REMOTE_MODELS_FILE` | *(unset)* | Path on that VM whose models.json gets rewritten; sync is skipped when unset |
| `CORS_ORIGINS` | *(none)* | Comma-separated allowed origins |
| `EBS_GB` | `45` | EBS size used for cost estimates |

Model presets live in `models.json`; add entries with the same keys to make them selectable. Text-only models need no `model_mmproj`; multimodal models work by setting it to the projector filename (e.g. `mmproj-F16.gguf`).

## Security

The web UI can run `terraform apply`/`destroy` and SSH commands, so **it is an administrative tool**. It has no authentication.

- It binds to `127.0.0.1` by default. If you set `APP_HOST=0.0.0.0` to reach it from a phone, put it behind a reverse proxy with authentication and do not expose it to the public internet.
- Restrict `ssh_allowed_cidr` to your own IP instead of `0.0.0.0/0`.
- Keep AWS credentials, `terraform.tfstate`, and `.spot-tracker.json` private. They are gitignored.

## Cost

You are billed for the spot instance and its EBS volume while it exists. An idle-termination CloudWatch alarm stops an idle instance using low CPU, but always verify the instance is gone with `make down`. Spot capacity and pricing vary by region and AZ.

## License

MIT — see [LICENSE](LICENSE).
