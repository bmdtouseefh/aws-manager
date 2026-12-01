variable "region" {
  description = "AWS region to deploy into"
  type        = string
  default     = "us-east-2"
}

variable "ami" {
  description = "Ubuntu AMI ID for the selected region (must have NVIDIA drivers/GPU support)"
  type        = string
  default     = "ami-0d3712cd39875e5fd"
}

variable "enable_s3_access" {
  description = "Create an IAM role/instance profile granting access to s3_bucket (not needed for the default Hugging Face download flow)"
  type        = bool
  default     = false
}

variable "s3_bucket" {
  description = "S3 bucket the instance may read/write (only used when enable_s3_access = true)"
  type        = string
  default     = "llm-models-bucket"
}

variable "key_pair_name" {
  description = "Name of the EC2 key pair to create"
  type        = string
  default     = "llama-key"
}

variable "ssh_public_key_path" {
  description = "Path to the local SSH public key used for the EC2 key pair"
  type        = string
  default     = "~/.ssh/id_rsa.pub"
}

variable "ssh_private_key_path" {
  description = "Path to the local SSH private key (used in the connection outputs)"
  type        = string
  default     = "~/.ssh/id_rsa"
}

variable "ssh_allowed_cidr" {
  description = "CIDR allowed to reach SSH (restrict to your own IP in production)"
  type        = string
  default     = "0.0.0.0/0"
}

variable "ebs_volume_size" {
  description = "Root EBS volume size in GB"
  type        = number
  default     = 45
}

variable "instance_type" {
  description = "EC2 instance type"
  type        = string
  default     = "g6e.xlarge"
}

variable "model_repo" {
  description = "Hugging Face repo (e.g. unsloth/Qwen3.6-27B-GGUF)"
  type        = string
  default     = "unsloth/Qwen3.6-27B-GGUF"
}

variable "model_file_pattern" {
  description = "HF download glob pattern (e.g. *Q4_K_M.gguf)"
  type        = string
  default     = "*Q4_K_M.gguf"
}

variable "model_filename" {
  description = "Exact filename on disk for llama.cpp -m flag"
  type        = string
  default     = "Qwen3.6-27B-Q4_K_M.gguf"
}

variable "model_mmproj" {
  description = "Optional multimodal projector filename (e.g. mmproj-F16.gguf). Leave empty for text-only models."
  type        = string
  default     = ""
}

variable "context_length" {
  description = "LLM context length (-c flag)"
  type        = number
  default     = 228000
}

variable "gpu_layers" {
  description = "Number of layers to offload to GPU (--n-gpu-layers)"
  type        = number
  default     = 99
}
