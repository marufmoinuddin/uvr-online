# Deployment

## Prerequisites

**With a GPU:**

- Docker with the **NVIDIA Container Toolkit** (`nvidia-ctk runtime configure`)
- An NVIDIA GPU (≥ 4 GB VRAM recommended for smaller models)
- Compute capability **≥ 7.0** for the default image; Maxwell/Pascal (5.x/6.x)
  need the `cu126` override — see [Legacy GPU](#legacy-gpu-maxwell--pascal)
- ~10 GB free disk for the CUDA base image and the torch CUDA wheels

**Without a GPU (CPU mode):**

- Docker (no NVIDIA toolkit needed)
- 4+ CPU cores, 4 GB RAM (8 GB recommended for Demucs models)
- ~4 GB free disk for the CPU image and the torch CPU wheels

Inference is self-contained — there is no MSST-WebUI checkout to install or mount.

## Docker Compose

```bash
cd /path/to/uvr-online
docker compose up -d --build

# optional — every value already has a working default
cp .env.example .env
```

### CPU-only

On a machine with no NVIDIA GPU, use the override file. It replaces the `api`
service with the CPU image, clears the GPU device reservation, and pins the
worker to the CPU:

```bash
docker compose -f docker-compose.yml -f docker-compose.cpu.yml up -d --build
```

> The override is a separate file rather than a Compose **profile** on purpose:
> Compose *merges* files, so a second `api` service declared under a `cpu`
> profile would be merged into the GPU one rather than replacing it — and both
> would try to bind port 8000.

### Legacy GPU (Maxwell / Pascal)

PyTorch's CUDA 12.8 wheels only contain kernels for compute capability 7.0 and
newer. On an older card (5.x/6.x — GeForce 940MX, GTX 970, GTX 1050 …) the
card is visible but inference fails immediately with
`CUDA error: no kernel image is available for execution on the device`.
Use the CUDA 12.6 override, which pulls the `cu126` tag of the same image:

```bash
docker compose -f docker-compose.yml -f docker-compose.cu126.yml up -d --build
```

`/api/health` distinguishes the two conditions: `"gpu": true` means the driver
sees a card, `"gpuUsable": true` means the installed torch build has kernels
for it. With `UVR_DEVICE=auto` an unusable card falls back to the CPU with a
warning; `UVR_DEVICE=cuda` refuses to start and explains the mismatch.

Services:

| Service | Port | Notes |
|---------|------|-------|
| `web` | 3000 | Next.js standalone build, runs `node server.js` |
| `api` | 8000 | FastAPI worker, NVIDIA device reservation (CPU override: no reservation, `UVR_DEVICE=cpu`) |

Host bind mounts (no named volumes):

| Host path | Container | Notes |
|-----------|-----------|-------|
| `./api` | `/app` | worker code — restart to pick up edits (`uvicorn` has no `--reload`) |
| `./models` | `/data/models` | weight cache; inspectable, and seedable by hand |
| `./output` | `/data/output` | results, `jobs.json`, and uploads |
| `~/music` | `/data/input:ro` | optional input drop folder |

⚠️ The `api` container runs as **root**, so anything it writes under `./output`
is root-owned and the host user can no longer create per-job upload directories
there. For development prefer `./run-local.sh`, which writes to `./output-local`.
The clean fix is a `user: "${UID}:${GID}"` entry on the service plus a one-time
`sudo chown -R $USER output`.

## Smoke test

```bash
curl -s localhost:8000/api/health    # inspect the reported device and thread budget
curl -s localhost:8000/api/models | head -c 200
curl -s localhost:3000 | head        # HTML
```

On a CPU-only stack the health endpoint reports `"device":"cpu"`,
`"cpuMode":true`, the CPU thread budget, the list of CPU-capable models and
the CPU-mode limits — all of which the UI reads to label what it can run.

CPU mode supports a **limited set of models** (the ones measured to finish a
2-minute clip in roughly 5–6 minutes). Others are disabled because they are
too slow; the picker marks them "No CPU" and the worker refuses them up
front. The current set and the cutoff are in
[README](../README.md#cpu-mode) and the
[benchmark results](results/cpu-benchmark-2026-10-22.md).

## Bare metal (no Docker)

`uv` provisions its own interpreter: the host Python may be newer than the CUDA
wheels support (the torch CUDA wheels have no 3.13+ builds).

```bash
cd /path/to/uvr-online/api
./run-local.sh          # first run does `uv sync`; then http://localhost:8000
```

`run-local.sh` exports `MODEL_CATALOG`, `MODEL_STORE` (`../models`) and
`OUTPUT_ROOT` (`../output-local`), and honours `PORT` and env overrides.

Web:

```bash
cd /path/to/uvr-online/web
npm install
npm run dev        # or: npm run build && npm start
```

Point the web build at the local worker with
`NEXT_PUBLIC_WS_URL=ws://localhost:8000` — the browser opens the job socket
itself. The `/api/*` proxy needs no configuration because it already defaults to
`http://localhost:8000`.

## Adding models

Add the entry to **both** `api/models.json` (id-keyed) and
`web/src/lib/models.ts` (`MODEL_CATALOG`) — the UI filters on its own static copy,
so a flag present only in the backend never reaches the picker. See
[Architecture](ARCHITECTURE.md).

Weight resolution needs one of:

1. `"download"` — an explicit HuggingFace file list:

   ```json
   "download": {
     "repo": "<org>/<repo>",
     "revision": "main",
     "files": [
       { "remote": "mel_band_roformer/foo.ckpt", "dest": "foo.ckpt" },
       { "remote": "mel_band_roformer/foo_config.yaml", "dest": "config.yaml" }
     ]
   }
   ```

   List the real filenames first with
   `curl -s https://huggingface.co/api/models/<repo> | jq '.siblings[].rfilename'`.
   A RoFormer needs **both** the `.ckpt` and its matching config YAML — a
   checkpoint without its own config cannot be loaded, and substituting a
   different config silently loads the wrong architecture.
2. `"registry": "<filename>"` — an exact name from
   `Separator().list_supported_model_files()`.
3. `"unsupported": true` — when neither exists, so the picker hides the entry
   instead of failing at runtime.

Restart the worker; the model then appears in `/api/models` and the picker.

## CI

`.github/workflows/ci.yml` runs web lint + typecheck + build, an API
`py_compile` and `docker compose build` on every push. See the repo root for the
workflow file.