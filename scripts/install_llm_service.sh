#!/usr/bin/env bash
set -euo pipefail

# Install NetGuard's remote llama.cpp CUDA LLM server as a systemd service.
# Run this on the remote GPU host with sudo:
#   sudo bash install_llm_service.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/netguard-llm"
ENV_FILE="/etc/netguard-llm.env"
SERVICE_FILE="/etc/systemd/system/netguard-llm.service"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root: sudo bash $0" >&2
  exit 1
fi

mkdir -p "${INSTALL_DIR}/models"
install -m 0755 "${SCRIPT_DIR}/run_local_llm.py" "${INSTALL_DIR}/run_local_llm.py"
install -m 0644 "${SCRIPT_DIR}/netguard-llm.service" "${SERVICE_FILE}"

if [[ ! -f "${ENV_FILE}" ]]; then
  API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  cat > "${ENV_FILE}" <<EOF
LLAMA_CPP_HOST=0.0.0.0
LLAMA_CPP_PORT=8080
LLAMA_CPP_MODE=auto
LLM_MODELS_DIR=/opt/netguard-llm/models
LLM_HF_REPO=unsloth/Qwen3.5-9B-GGUF
LLAMA_CPP_MODEL_FILE=Qwen3.5-9B-Q4_K_M.gguf
LLAMA_CPP_MODEL=Qwen3.5-9B
LLAMA_CPP_NUM_CTX=8192
LLAMA_CPP_GPU_LAYERS=99
LLAMA_CPP_API_KEY=${API_KEY}
EOF
  chmod 0600 "${ENV_FILE}"
  echo "[ok] Created ${ENV_FILE} with a generated LLAMA_CPP_API_KEY."
  echo "     Put this key into NetGuard's .env as OPENAI_API_KEY=${API_KEY}"
else
  echo "[info] Keeping existing ${ENV_FILE}"
fi

systemctl daemon-reload
systemctl enable netguard-llm.service

echo
echo "Installed netguard-llm.service!"
echo "  Start:   sudo systemctl start netguard-llm"
echo "  Stop:    sudo systemctl stop netguard-llm"
echo "  Restart: sudo systemctl restart netguard-llm"
echo "  Status:  sudo systemctl status netguard-llm"
echo "  Logs:    sudo journalctl -u netguard-llm -f"
echo "  Config:  sudo nano ${ENV_FILE}"
