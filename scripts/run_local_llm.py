#!/usr/bin/env python3
"""Download Qwen3.5-9B GGUF and start a llama.cpp OpenAI-compatible server on the host.

Supports running either:
  - a local `llama-server` binary (built with CUDA), or
  - the official `ghcr.io/ggml-org/llama.cpp:server-cuda` Docker container (`--gpus all`).

Examples:
  # Download Qwen3.5-9B Q4_K_M and expose on 0.0.0.0:8080 (auto-picks llama-server or Docker)
  python3 scripts/run_local_llm.py

  # Only download the model
  python3 scripts/run_local_llm.py --download-only

  # Start with an optional API key and custom port
  python3 scripts/run_local_llm.py --host 0.0.0.0 --port 8080 --api-key my-secret-key

  # Force Docker CUDA mode
  python3 scripts/run_local_llm.py --mode docker

Then attach it in NetGuard (Infra AI -> Local LLM):
  - Provider: local_openai
  - Base URL (NetGuard in Docker): http://host.docker.internal:8080/v1
  - Base URL (NetGuard on host):   http://127.0.0.1:8080/v1
  - Model: Qwen3.5-9B
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

DEFAULT_HF_REPO = os.environ.get("LLM_HF_REPO", "unsloth/Qwen3.5-9B-GGUF")
DEFAULT_MODEL_FILE = os.environ.get("LLAMA_CPP_MODEL_FILE", "Qwen3.5-9B-Q4_K_M.gguf")
DEFAULT_ALIAS = os.environ.get("LLAMA_CPP_MODEL", "Qwen3.5-9B")
DEFAULT_MODELS_DIR = os.environ.get("LLM_MODELS_DIR", "./models")
DEFAULT_HOST = os.environ.get("LLAMA_CPP_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("LLAMA_CPP_PORT", "8080"))
DEFAULT_CTX = int(os.environ.get("LLAMA_CPP_NUM_CTX", "8192"))
DEFAULT_GPU_LAYERS = int(os.environ.get("LLAMA_CPP_GPU_LAYERS", "99"))
DEFAULT_DOCKER_IMAGE = os.environ.get("LLAMA_CPP_DOCKER_IMAGE", "ghcr.io/ggml-org/llama.cpp:server-cuda")


def download_model(repo_id: str, filename: str, models_dir: Path) -> Path:
    """Download a GGUF file from Hugging Face into `models_dir`."""
    models_dir.mkdir(parents=True, exist_ok=True)
    target_path = models_dir / filename

    if target_path.exists() and target_path.stat().st_size > 0:
        size_gb = target_path.stat().st_size / (1024**3)
        print(f"[ok] Model already present: {target_path} ({size_gb:.2f} GiB)")
        return target_path

    print(f"[dl] Downloading {repo_id}/{filename} -> {target_path}")

    # Prefer huggingface_hub if installed (supports resume, mirrors, HF_TOKEN)
    try:
        from huggingface_hub import hf_hub_download  # type: ignore[import-not-found]

        downloaded = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            local_dir=str(models_dir),
            token=os.environ.get("HF_TOKEN") or None,
        )
        path = Path(downloaded)
        size_gb = path.stat().st_size / (1024**3)
        print(f"[ok] Download complete: {path} ({size_gb:.2f} GiB)")
        return path
    except ImportError:
        print("[info] `huggingface_hub` not installed; falling back to direct HTTP download.")

    url = f"https://huggingface.co/{repo_id}/resolve/main/{filename}?download=true"
    tmp_path = target_path.with_suffix(target_path.suffix + ".part")
    headers = {"User-Agent": "NetGuard-Local-LLM-Runner/1.0"}
    hf_token = os.environ.get("HF_TOKEN")
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req) as resp, tmp_path.open("wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded_bytes = 0
            chunk_size = 8 * 1024 * 1024
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                downloaded_bytes += len(chunk)
                if total > 0:
                    pct = downloaded_bytes * 100.0 / total
                    mb_done = downloaded_bytes / (1024**2)
                    mb_total = total / (1024**2)
                    print(f"\r     {pct:5.1f}% ({mb_done:.1f} / {mb_total:.1f} MiB)", end="", flush=True)
            if total > 0:
                print()
        tmp_path.replace(target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    size_gb = target_path.stat().st_size / (1024**3)
    print(f"[ok] Download complete: {target_path} ({size_gb:.2f} GiB)")
    return target_path


def _print_connection_info(host: str, port: int, alias: str, api_key: str | None) -> None:
    print()
    print("=" * 68)
    print("NetGuard Local LLM Server (llama.cpp · CUDA · OpenAI-compatible API)")
    print(f"  Listening on:            http://{host}:{port}")
    print(f"  OpenAI API (host):       http://127.0.0.1:{port}/v1")
    print(f"  OpenAI API (Docker):     http://host.docker.internal:{port}/v1")
    print(f"  Model alias:             {alias}")
    print(f"  API key required:        {'yes' if api_key else 'no'}")
    print("=" * 68)
    if host == "0.0.0.0" and not api_key:
        print(
            "[warn] Bound to 0.0.0.0 without --api-key. Ensure your host firewall "
            "restricts port access to trusted NetGuard/LAN hosts."
        )
    print()


def start_binary_server(
    model_path: Path,
    *,
    host: str,
    port: int,
    ctx_size: int,
    gpu_layers: int,
    alias: str,
    api_key: str | None,
) -> int:
    binary = shutil.which("llama-server")
    if not binary:
        raise FileNotFoundError("`llama-server` binary not found in PATH.")

    cmd = [
        binary,
        "-m", str(model_path),
        "--host", host,
        "--port", str(port),
        "-c", str(ctx_size),
        "--n-gpu-layers", str(gpu_layers),
        "--alias", alias,
    ]
    if api_key:
        cmd.extend(["--api-key", api_key])

    _print_connection_info(host, port, alias, api_key)
    print("[run]", " ".join(cmd))
    return subprocess.call(cmd)


def start_docker_server(
    model_path: Path,
    *,
    image: str,
    host: str,
    port: int,
    ctx_size: int,
    gpu_layers: int,
    alias: str,
    api_key: str | None,
) -> int:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        raise FileNotFoundError("`docker` binary not found in PATH.")

    models_dir = model_path.resolve().parent
    tty_flags = ["-it"] if sys.stdin.isatty() else []
    cmd = [
        docker_bin, "run", "--rm", *tty_flags,
        "--gpus", "all",
        "--name", "netguard-llama-cpp",
        "-p", f"{host}:{port}:8080",
        "-v", f"{models_dir}:/models:ro",
        image,
        "-m", f"/models/{model_path.name}",
        "--host", "0.0.0.0",
        "--port", "8080",
        "-c", str(ctx_size),
        "--n-gpu-layers", str(gpu_layers),
        "--alias", alias,
    ]
    if api_key:
        cmd.extend(["--api-key", api_key])

    _print_connection_info(host, port, alias, api_key)
    print("[run]", " ".join(cmd))
    return subprocess.call(cmd)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download Qwen3.5-9B GGUF and start the exposed llama.cpp CUDA server on the host."
    )
    parser.add_argument("--repo", default=DEFAULT_HF_REPO, help=f"Hugging Face repo ID (default: {DEFAULT_HF_REPO})")
    parser.add_argument("--file", default=DEFAULT_MODEL_FILE, help=f"GGUF filename (default: {DEFAULT_MODEL_FILE})")
    parser.add_argument("--models-dir", default=DEFAULT_MODELS_DIR, help=f"Directory to store models (default: {DEFAULT_MODELS_DIR})")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Exposed TCP port (default: {DEFAULT_PORT})")
    parser.add_argument("--ctx-size", type=int, default=DEFAULT_CTX, help=f"Context length (default: {DEFAULT_CTX})")
    parser.add_argument("--gpu-layers", type=int, default=DEFAULT_GPU_LAYERS, help=f"CUDA layers to offload (default: {DEFAULT_GPU_LAYERS})")
    parser.add_argument("--alias", default=DEFAULT_ALIAS, help=f"OpenAI model alias (default: {DEFAULT_ALIAS})")
    parser.add_argument("--api-key", default=os.environ.get("LLAMA_CPP_API_KEY"), help="Optional bearer API key")
    parser.add_argument("--image", default=DEFAULT_DOCKER_IMAGE, help=f"Docker image for CUDA mode (default: {DEFAULT_DOCKER_IMAGE})")
    parser.add_argument(
        "--mode",
        choices=("auto", "binary", "docker"),
        default="auto",
        help="Run using local `llama-server` binary or Docker CUDA container (default: auto)",
    )
    parser.add_argument("--download-only", action="store_true", help="Download the model and exit without starting the server")
    parser.add_argument("--skip-download", action="store_true", help="Skip downloading and use the local model file directly")
    args = parser.parse_args()

    models_dir = Path(args.models_dir).expanduser().resolve()
    model_path = models_dir / args.file

    if not args.skip_download:
        model_path = download_model(args.repo, args.file, models_dir)
    elif not model_path.exists():
        print(f"[error] Model file not found: {model_path}", file=sys.stderr)
        return 1

    if args.download_only:
        return 0

    mode = args.mode
    if mode == "auto":
        if shutil.which("llama-server"):
            mode = "binary"
        elif shutil.which("docker"):
            mode = "docker"
        else:
            print(
                "[error] Neither `llama-server` nor `docker` was found in PATH. "
                "Install llama.cpp (CUDA) or Docker + NVIDIA Container Toolkit.",
                file=sys.stderr,
            )
            return 1

    if mode == "binary":
        return start_binary_server(
            model_path,
            host=args.host,
            port=args.port,
            ctx_size=args.ctx_size,
            gpu_layers=args.gpu_layers,
            alias=args.alias,
            api_key=args.api_key,
        )
    return start_docker_server(
        model_path,
        image=args.image,
        host=args.host,
        port=args.port,
        ctx_size=args.ctx_size,
        gpu_layers=args.gpu_layers,
        alias=args.alias,
        api_key=args.api_key,
    )


if __name__ == "__main__":
    raise SystemExit(main())
