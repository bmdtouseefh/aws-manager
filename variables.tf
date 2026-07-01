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
