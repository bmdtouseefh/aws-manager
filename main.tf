provider "aws" {
  region = var.region
}

# -------------------------------------------------------------------------
# IAM (OPTIONAL): Grants the EC2 instance read/write access to an S3 bucket.
# Only created when enable_s3_access = true. The default Hugging Face flow
# below does not need this.
# -------------------------------------------------------------------------
resource "aws_iam_role" "s3_rw_role" {
  count = var.enable_s3_access ? 1 : 0
  name  = "llama_cpp_s3_rw_role"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" } }]
  })
}

# Custom Policy for Read/Write on your specific bucket
resource "aws_iam_role_policy" "s3_rw_policy" {
  count = var.enable_s3_access ? 1 : 0
  name  = "llama_s3_rw_policy"
  role  = one(aws_iam_role.s3_rw_role[*].id)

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
          "arn:aws:s3:::${var.s3_bucket}",
          "arn:aws:s3:::${var.s3_bucket}/*"
        ]
      }
    ]
  })
}

resource "aws_iam_instance_profile" "s3_profile" {
  count = var.enable_s3_access ? 1 : 0
  name  = "llama_cpp_s3_profile"
  role  = one(aws_iam_role.s3_rw_role[*].name)
}
# -------------------------------------------------------------------------
# INFRASTRUCTURE & NETWORK
# -------------------------------------------------------------------------

resource "aws_key_pair" "deployer" {
  key_name   = var.key_pair_name
  public_key = file(pathexpand(var.ssh_public_key_path))
}

resource "aws_security_group" "ollama_sg" {
  name        = "ollama_sg"
  description = "Allow SSH inbound traffic"
  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.ssh_allowed_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}


# -------------------------------------------------------------------------
# COMPUTE: Speed Optimized Spot Instance Configuration
# -------------------------------------------------------------------------
resource "aws_instance" "ollama_server" {
  ami                    = var.ami
  instance_type          = var.instance_type
  key_name               = aws_key_pair.deployer.key_name
  vpc_security_group_ids = [aws_security_group.ollama_sg.id]
  iam_instance_profile   = one(aws_iam_instance_profile.s3_profile[*].name)

  instance_market_options {
    market_type = "spot"
    spot_options { spot_instance_type = "one-time" }
  }

  root_block_device {
    volume_size = var.ebs_volume_size
    volume_type = "gp3"
  }

  # Startup Script: install hf, download the model to NVMe, run llama.cpp
  user_data = <<-EOF
#!/bin/bash
set -e

LOG_FILE="script_debug_$(date +%Y%m%d_%H%M%S).log"
exec > >(tee -a "$LOG_FILE") 2>&1


curl -LsSf https://astral.sh/uv/install.sh | sh
/root/.local/bin/uv tool install huggingface_hub
echo "-> Successfully installed huggingface_hub."
export HF_XET_HIGH_PERFORMANCE=1
export HF_XET_RECONSTRUCT_WRITE_SEQUENTIALLY=1
export HF_XET_CHUNK_CACHE_SIZE_BYTES=0
export HF_XET_NUM_CONCURRENT_RANGE_GETS=64
MMPROJ_ARGS=()
%{if var.model_mmproj != ""}MMPROJ_ARGS=("${var.model_mmproj}")%{endif}
/root/.local/bin/hf download ${var.model_repo} '${var.model_file_pattern}' "$${MMPROJ_ARGS[@]}" --local-dir /opt/dlami/nvme/models

docker pull ghcr.io/ggml-org/llama.cpp:server-cuda-b9828

MMPROJ_DOCKER=()
%{if var.model_mmproj != ""}MMPROJ_DOCKER=(--mmproj /models/${var.model_mmproj})%{endif}
docker run --gpus all \
  -v /opt/dlami/nvme/models:/models \
  -p 8080:8080 \
  --name llama_server \
  ghcr.io/ggml-org/llama.cpp:server-cuda-b9828 \
  -m /models/${var.model_filename} "$${MMPROJ_DOCKER[@]}" \
  --port 8080 \
  --host 0.0.0.0 \
  --n-gpu-layers ${var.gpu_layers} -c ${var.context_length} -fa on -ctk q8_0 -ctv q8_0 --no-warmup


echo "Waiting for llama.cpp server to initialize (checking http://127.0.0.1:8080)..."
until curl -s http://127.0.0.1:8080 > /dev/null; do
  sleep 5
done

echo "SUCCESS: llama.cpp server is fully initialized and ready on port 8080."
  EOF

  tags = { Name = "Llama-CPP-GPU-Server" }
}


resource "aws_cloudwatch_metric_alarm" "idle_termination" {
  alarm_name          = "ollama-server-precision-idle-termination"
  comparison_operator = "LessThanOrEqualToThreshold"
  evaluation_periods  = "3" # Must be idle for 3 consecutive intervals
  metric_name         = "CPUUtilization"
  namespace           = "AWS/EC2"
  period              = "300" # 300 seconds = 5-minute intervals (15 mins total)
  statistic           = "Average"
  threshold           = "2" # Standard background noise floor for idle Linux AMIs
  alarm_description   = "Precision termination: Allowed 6-min boot + 9-min max idle buffer"

  alarm_actions = ["arn:aws:automate:${var.region}:ec2:terminate"]

  dimensions = {
    InstanceId = aws_instance.ollama_server.id
  }
}

output "connection_command" {
  value = "ssh -i ${var.ssh_private_key_path} -N -L *:8080:localhost:8080 ubuntu@${aws_instance.ollama_server.public_ip}"
}

output "connection" {
  value = "ssh -i ${var.ssh_private_key_path} ubuntu@${aws_instance.ollama_server.public_ip}"
}