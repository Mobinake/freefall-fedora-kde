# Local Grounder Setup (Holo2-4B on Fedora 45 KDE Plasma 6)

This guide configures an optional, loopback-only `llama-server` instance serving **Holo2-4B (`Q6_K` + `mmproj`)** for Freefall's `local_pointer` grounding mode.

## Target Hardware Profile

This setup targets **Fedora 45 KDE Plasma 6 (Wayland)** with an **AMD Radeon RX 6600 (Navi 23, 8 GB VRAM)** alongside an integrated AMD GPU.

- **Primary backend: Vulkan** (`mesa-vulkan-drivers`). Works out of the box on Fedora without proprietary stacks or kernel-version coupling.
- **Optional alternative: ROCm** (`HSA_OVERRIDE_GFX_VERSION=10.3.0`). Can offer slightly different kernel performance on Navi 23 (`gfx1032`), but requires ROCm user-space packages.
- **Portability note: CUDA**. Only applicable on NVIDIA GPUs (`-DGGML_CUDA=ON`); not used on AMD Radeon RX 6600 hosts.

## 1. Install or Build `llama-server`

Freefall does not install `llama-server` automatically. Build `llama.cpp` with Vulkan support enabled:

```bash
sudo dnf install -y \
  mesa-vulkan-drivers vulkan-tools vulkan-headers vulkan-loader-devel \
  glslc cmake gcc-c++ git

git clone https://github.com/ggml-org/llama.cpp.git
cmake -S llama.cpp -B llama.cpp/build -DGGML_VULKAN=ON -DCMAKE_BUILD_TYPE=Release
cmake --build llama.cpp/build --target llama-server -j"$(nproc)"
install -m 0755 llama.cpp/build/bin/llama-server "$HOME/.local/bin/llama-server"
```

Verify Vulkan sees the discrete RX 6600 and note its device index (important when an AMD iGPU is also present):

```bash
vulkaninfo --summary
```

If the iGPU appears before the RX 6600, pin the discrete GPU index with `GGML_VK_VISIBLE_DEVICES=<rx6600_index>`.

### Optional Alternative: ROCm (Navi 23)

If you prefer ROCm instead of Vulkan, build with HIP enabled and override the GFX target for Navi 23 (`gfx1032` -> `10.3.0`):

```bash
export HSA_OVERRIDE_GFX_VERSION=10.3.0
cmake -S llama.cpp -B llama.cpp/build-rocm -DGGML_HIP=ON -DCMAKE_BUILD_TYPE=Release
cmake --build llama.cpp/build-rocm --target llama-server -j"$(nproc)"
```

## 2. Download Holo2-4B `Q6_K` GGUF and `mmproj`

Store model weights under the default XDG directory:

```bash
MODEL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/freefall/models/holo2"
mkdir -p "$MODEL_DIR"
```

Download the `Q6_K` quantized Holo2-4B GGUF and its matching `mmproj` vision projector into `$MODEL_DIR`:

- `$MODEL_DIR/Holo2-4B-Q6_K.gguf`
- `$MODEL_DIR/mmproj-Holo2-4B-f16.gguf`

Verify SHA-256 digests against the upstream model card before running:

```bash
cd "$MODEL_DIR"
cat <<'EOF' > SHA256SUMS
<expected_sha256_for_Holo2-4B-Q6_K.gguf>  Holo2-4B-Q6_K.gguf
<expected_sha256_for_mmproj-Holo2-4B-f16.gguf>  mmproj-Holo2-4B-f16.gguf
EOF
sha256sum -c SHA256SUMS
```

Do not skip checksum verification for downloaded model artifacts.

## 3. VRAM Budget on AMD Radeon RX 6600 (8 GB)

Freefall queries the local grounder with strictly **stateless** 2-message requests (`system` + `user`, single JPEG, no conversation history). Keeping `--ctx-size 3072 --parallel 1` fits both the default `1280x720` grounder input (~903–962 tokens) and native `1920x1080` (~2093 tokens, which exceeds `2048` and returns HTTP 400 on Qwen3-VL) comfortably inside 8 GB VRAM:

| Component | Approximate VRAM |
| --- | --- |
| Holo2-4B `Q6_K` + `mmproj` + stateless KV cache (`--ctx-size 3072 --parallel 1`) | ~4.9 GB delta |
| Plasma 6 / KWin Wayland + active browser | ~1.4–1.5 GB |
| Total peak measured on RX 6600 (`card1`) | ~6.46 / 8.18 GB (~1.7 GB headroom) |

Inspect current AMD DRM VRAM usage directly via sysfs (replace `card1` with the card showing ~8 GB total):

```bash
for card in /sys/class/drm/card*/device; do
  if [ -r "$card/mem_info_vram_total" ]; then
    echo "$card: used=$(cat "$card/mem_info_vram_used") total=$(cat "$card/mem_info_vram_total")"
  fi
done
```

## 4. Launch `llama-server`

Use the repository wrapper [start_holo2.sh](../scripts/local_grounder/start_holo2.sh):

```bash
# Preview the exact command without requiring the binary or weights:
bash scripts/local_grounder/start_holo2.sh --dry-run

# Verify binary, model, and mmproj are present:
bash scripts/local_grounder/start_holo2.sh --check

# Start the loopback-only OpenAI-compatible server:
bash scripts/local_grounder/start_holo2.sh
```

Default flags:

- `--host 127.0.0.1`
- `--port 8089`
- `--ctx-size 3072`
- `--n-gpu-layers 99`
- `--parallel 1`
- `--alias holo2-4b`

The server exposes `http://127.0.0.1:8089/v1/chat/completions`.

### Configurable Environment Variables

| Variable | Default |
| --- | --- |
| `LLAMA_SERVER_BIN` | `llama-server` |
| `HOLO2_MODEL_DIR` | `${XDG_DATA_HOME:-$HOME/.local/share}/freefall/models/holo2` |
| `HOLO2_MODEL_FILE` | `Holo2-4B-Q6_K.gguf` |
| `HOLO2_MMPROJ_FILE` | `mmproj-Holo2-4B-f16.gguf` |
| `HOLO2_HOST` | `127.0.0.1` |
| `HOLO2_PORT` | `8089` |
| `HOLO2_CTX_SIZE` | `3072` |
| `HOLO2_GPU_LAYERS` | `99` |
| `HOLO2_PARALLEL` | `1` |
| `HOLO2_ALIAS` | `holo2-4b` |
| `HOLO2_EXTRA_ARGS` | *(empty)* |

## 5. Configure Freefall

Enable local pointer grounding in your Freefall config file:

```toml
grounding_mode = "local_pointer"
local_grounder_url = "http://127.0.0.1:8089/v1/chat/completions"
local_grounder_model = "holo2-4b"
local_grounder_timeout_s = 4.0
local_grounder_max_width = 1280
planner_light_max_width = 960
planner_light_jpeg_quality = 70
```

Or via environment variables:

```bash
export FREEFALL_GROUNDING_MODE=local_pointer
export FREEFALL_LOCAL_GROUNDER_URL=http://127.0.0.1:8089/v1/chat/completions
export FREEFALL_LOCAL_GROUNDER_MODEL=holo2-4b
export FREEFALL_LOCAL_GROUNDER_TIMEOUT_S=4.0
export FREEFALL_LOCAL_GROUNDER_MAX_WIDTH=1280
export FREEFALL_PLANNER_LIGHT_MAX_WIDTH=960
export FREEFALL_PLANNER_LIGHT_JPEG_QUALITY=70
```

Keep the server bound to loopback (`127.0.0.1`). Screenshots remain local and non-loopback plain HTTP URLs are rejected by Freefall's URL guard.

## 6. Benchmark and Self-Test

Run [bench_holo2.py](../scripts/local_grounder/bench_holo2.py) to validate the client pipeline and measure live latency/accuracy on 10 deterministic 1920x1080 JPEG captures containing small (16–18 px) targets:

```bash
# Safe offline self-test (embedded loopback mock server, no GPU or weights needed):
python3 scripts/local_grounder/bench_holo2.py --mode synthetic
python3 scripts/local_grounder/bench_holo2.py --mode synthetic --json

# Live benchmark against a running llama-server instance (defaults to --grounder-max-width 1280):
python3 scripts/local_grounder/bench_holo2.py --mode live \
  --url http://127.0.0.1:8089/v1/chat/completions \
  --timeout 4.0

# Optional full 1920x1080 probe without downscaling:
python3 scripts/local_grounder/bench_holo2.py --mode live --grounder-max-width 0 --timeout 10.0
```

## Measured Defaults on AMD Radeon RX 6600 (Vulkan `b13810`)

Defaulting `local_grounder_max_width = 1280` keeps cold inference well under the `4.0 s` timeout with lower GPU compute and fan noise than native `1920x1080`, while still remapping `0..1000` coordinates to full active-frame pixels (and keeping 2x zoom refinement on full-res crops):

| Grounder Input | `ctx-size` | Parse / Hit (16–18 px) | Cold p50 / p95 (ms) | Mean / Max Error (px) | Peak VRAM (`card1`) |
| --- | ---: | --- | --- | --- | --- |
| `1920x1080` (`--grounder-max-width 0`) | `3072` | 100% / 100% (10/10) | 4214 / 4734 | 3.53 / 7.07 | 6463.0 / 8176.0 MiB |
| `1280x720` (default `1280`) | `3072` | 100% / 100% (10/10) | 1812 / 1879 | 2.99 / 5.10 | 6456.4 / 8176.0 MiB |

VRAM reporting prefers AMD sysfs (`/sys/class/drm/card*/device/mem_info_vram_used`, selecting the discrete GPU with the largest `mem_info_vram_total`), falling back to `rocm-smi` and then `nvidia-smi`.

## 7. Optional `systemd --user` Service

Install the wrapper script and the template unit [freefall-holo2-grounder.service](../systemd/freefall-holo2-grounder.service):

```bash
install -m 0755 scripts/local_grounder/start_holo2.sh "$HOME/.local/bin/freefall-start-holo2"
mkdir -p "$HOME/.config/systemd/user"
install -m 0644 systemd/freefall-holo2-grounder.service "$HOME/.config/systemd/user/freefall-holo2-grounder.service"
systemctl --user daemon-reload
systemctl --user enable --now freefall-holo2-grounder.service
systemctl --user status freefall-holo2-grounder.service
journalctl --user -u freefall-holo2-grounder.service -f
```

Override defaults cleanly via a drop-in (`systemctl --user edit freefall-holo2-grounder.service`):

```ini
[Service]
Environment=GGML_VK_VISIBLE_DEVICES=0
# Or, if using ROCm instead of Vulkan:
# Environment=HSA_OVERRIDE_GFX_VERSION=10.3.0
```

## Troubleshooting

- **Slow inference / low VRAM usage on RX 6600 host**: Confirm `vulkaninfo --summary` lists the RX 6600 and set `GGML_VK_VISIBLE_DEVICES` so `llama-server` does not select the integrated AMD GPU.
- **Out-of-memory error**: Keep `--ctx-size 3072 --parallel 1`, close heavy WebGL/video tabs, or switch to a smaller quantization if other GPU workloads exceed ~1.7 GB.
- **Connection refused in `--mode live`**: Run `bash scripts/local_grounder/start_holo2.sh --check` and confirm the service is listening on `127.0.0.1:8089`.
- **Timeouts under Freefall**: Check live p95 latency with `bench_holo2.py --mode live` and adjust `FREEFALL_LOCAL_GROUNDER_TIMEOUT_S` if needed.
