provider "aws" {
    region = "us-east-2"
}

# -------------------------------------------------------------------------
# IAM SECURITY: Grants the EC2 instance permission to read from your S3 bucket
# -------------------------------------------------------------------------
# IAM Role for the EC2
resource "aws_iam_role" "s3_rw_role" {
  name = "llama_cpp_s3_rw_role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17",
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" } }]
  })
}

# Custom Policy for Read/Write on your specific bucket
resource "aws_iam_role_policy" "s3_rw_policy" {
  name = "llama_s3_rw_policy"
  role = aws_iam_role.s3_rw_role.id

  policy = jsonencode({
    Version = "2012-10-17",
    Statement = [
      {
        Sid    = "AllowListAndReadWrite",
        Effect = "Allow",
        Action = [
          "s3:ListBucket",
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject" # Optional: in case you want to clean up old models
        ],
        Resource = [
          "arn:aws:s3:::llm-models-bmth",
          "arn:aws:s3:::llm-models-bmth/*"
        ]
      }
    ]
  })
}

resource "aws_iam_instance_profile" "s3_profile" {
  name = "llama_cpp_s3_profile"
  role = aws_iam_role.s3_rw_role.name
}
# -------------------------------------------------------------------------
# INFRASTRUCTURE & NETWORK
# -------------------------------------------------------------------------

resource "aws_key_pair" "deployer"{
    key_name   = "ollama-key" # Retained original naming per request
    public_key = file("~/.ssh/ollama_aws.pub")
}

resource "aws_security_group" "ollama_sg" {
  name        = "ollama_sg"
  description = "Allow SSH inbound traffic"
  ingress { 
    from_port = 22 
    to_port = 22
     protocol = "tcp"
     cidr_blocks = ["0.0.0.0/0"]
   }
  egress  { 
    from_port = 0
   to_port = 0
   protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"] 
    }
}


# -------------------------------------------------------------------------
# COMPUTE: Speed Optimized Spot Instance Configuration
# -------------------------------------------------------------------------
resource "aws_instance" "ollama_server" {
  ami                    = "ami-0d3712cd39875e5fd" # Ubuntu Base
  instance_type          = var.instance_type 
  key_name               = aws_key_pair.deployer.key_name
  vpc_security_group_ids = [aws_security_group.ollama_sg.id]
  iam_instance_profile   = aws_iam_instance_profile.s3_profile.name # Injected IAM role for S3

  instance_market_options {
    market_type = "spot"
    spot_options { spot_instance_type = "one-time" }
  }

  # Minimizing root EBS size to 20GB since models live on ephemeral NVMe
  root_block_device {
    volume_size = 45
    volume_type = "gp3"
  }

  # Startup Script optimized for native llama.cpp + S3 + NVMe mapping
  user_data = <<-EOF
#!/bin/bash
set -e

# --- Logging Configuration ---
LOG_FILE="script_debug_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$LOG_FILE") 2>&1
echo "====================================================="
echo "Starting Deployment Script. Logs are being saved to $LOG_FILE"
echo "====================================================="

# 1. Mount the raw internal NVMe device to zero-cost, hyper-fast local scratch space
echo "[STEP 1] Starting NVMe device setup and mounting..."
mkdir -p /mnt/nvme
# echo "-> Creating directory /mnt/nvme"
# mkfs.ext4 /dev/nvme1n1 || true
# echo "-> Formatting /dev/nvme1n1 (ignoring errors if device is already formatted)"
# mount /dev/nvme1n1 /mnt/nvme
# echo "-> Mounting /dev/nvme1n1 to /mnt/nvme"
# chmod 777 /mnt/nvme
# echo "-> Setting permissions for /mnt/nvme"
mkdir -p /mnt/nvme/models
echo "-> Creating /mnt/nvme/models directory"

# 2. Install dependencies and download model
echo "[STEP 2] Installing dependencies and downloading model..."
echo "-> Successfully installed huggingface_hub."
curl -LsSf https://astral.sh/uv/install.sh | sh
/root/.local/bin/uv tool install huggingface_hub
echo "-> Successfully installed huggingface_hub."
export HF_XET_HIGH_PERFORMANCE=1
# 1. Kill the background page cache thrashing
export HF_XET_RECONSTRUCT_WRITE_SEQUENTIALLY=1

# 2. Prevent RAM buffer saturation on 32GB instances
export HF_XET_CHUNK_CACHE_SIZE_BYTES=0

# 3. Optimize parallel range requests for AWS network cards
export HF_XET_NUM_CONCURRENT_RANGE_GETS=64

echo "-> Downloading Qwen3.6-27B-GGUF model to /mnt/nvme/models..."



echo "-> Downloading ${var.model_repo} model..."
/root/.local/bin/hf download ${var.model_repo} '${var.model_file_pattern}' mmproj-F16.gguf --local-dir /opt/dlami/nvme/models
echo "-> Model download complete."
#/usr/local/bin/hf download unsloth/gemma-4-31B-it-GGUF --include *Q4_K_M.gguf --local-dir /opt/dlami/nvme/models
#HauhauCS/Qwen3.6-27B-Uncensored-HauhauCS-Aggressive
#Qwen3.6-27B-Uncensored-HauhauCS-Aggressive-IQ4_XS.gguf

# 3. Pull and run the pure, raw llama.cpp server distribution with CUDA offloading
echo "[STEP 3] Pulling and running llama.cpp server via Docker..."
docker pull ghcr.io/ggml-org/llama.cpp:server-cuda
echo "-> Docker image pulled successfully."

echo "-> Starting Docker container 'llama_server'..."
docker run --gpus all \
  -v /opt/dlami/nvme/models:/models \
  -p 8080:8080 \
  --name llama_server \
  ghcr.io/ggml-org/llama.cpp:server-cuda-b9828 \
  -m /models/${var.model_filename} --mmproj /models/mmproj-F16.gguf \
  --port 8080 \
  --host 0.0.0.0 \
  --n-gpu-layers ${var.gpu_layers} -c ${var.context_length} -fa on -ctk q8_0 -ctv q8_0 --no-warmup
echo "-> Docker container started. Waiting for health check..."

# Wait for pure llama.cpp health endpoint to settle
echo "Waiting for llama.cpp server to initialize (checking http://127.0.0.1:8080)..."
until curl -s http://127.0.0.1:8080 > /dev/null; do
  echo "-> Server not yet ready. Waiting 5 seconds..."
  sleep 5
done

echo "====================================================="
echo "SUCCESS: llama.cpp server is fully initialized and ready on port 8080."
echo "====================================================="

  EOF

  tags = { Name = "Llama-CPP-GPU-Server" }
}


resource "aws_cloudwatch_metric_alarm" "idle_termination" {
  alarm_name          = "ollama-server-precision-idle-termination"
  comparison_operator = "LessThanOrEqualToThreshold"
  evaluation_periods  = "3"         # Must be idle for 3 consecutive intervals
  metric_name         = "CPUUtilization"
  namespace           = "AWS/EC2"
  period              = "300"       # 300 seconds = 5-minute intervals (15 mins total)
  statistic           = "Average"
  threshold           = "2"         # Standard background noise floor for idle Linux AMIs
  alarm_description   = "Precision termination: Allowed 6-min boot + 9-min max idle buffer"
  
  alarm_actions       = ["arn:aws:automate:us-east-2:ec2:terminate"]

  dimensions = {
    InstanceId = aws_instance.ollama_server.id
  }
}

output "connection_command" {
  value = "ssh -i ~/.ssh/ollama_aws -N -L *:8080:localhost:8080 ubuntu@${aws_instance.ollama_server.public_ip}"
}

output "connection" {
  value = "ssh -i ~/.ssh/ollama_aws ubuntu@${aws_instance.ollama_server.public_ip}"
}