#!/usr/bin/env bash
# On the GPU machine: serve one gpt-oss model on port 8000 with Halo's vLLM image and the flags the RL eval serves it
# with (oqed_zero/hf_eval.sh in the Halo repo), so the model sees the chat format it was trained in. Run from the
# Halo repo's jinja-templates/gpt-oss (it holds gpt-oss-harmony.jinja). Any model already served is stopped first.
#   HF_TOKEN=... bash serve.sh <model>            # e.g. unsloth/gpt-oss-20b-BF16
#   HF_TOKEN=... bash serve.sh --fetch <model>    # only download it into the cache, to swap models fast later
set -euo pipefail
: "${HF_TOKEN:?pass HF_TOKEN: the trained models are private}"
IMAGE=${VLLM_IMAGE:-public.ecr.aws/whitecircle/halo:vllm-0.32.0-1.3.0}
CACHE=${HF_CACHE:-$HOME/hf-cache}
mkdir -p "$CACHE"

if [ "$1" = --fetch ]; then
    exec docker run --rm -e HF_TOKEN -v "$CACHE":/root/.cache/huggingface --entrypoint python3 "$IMAGE" \
        -c "from huggingface_hub import snapshot_download; snapshot_download('$2')"
fi
docker rm -f oqed-serve >/dev/null 2>&1 || true
docker run -d --name oqed-serve --gpus all --ipc host -p 127.0.0.1:8000:8000 --entrypoint vllm \
    -e HF_TOKEN -e VLLM_ENFORCE_STRICT_TOOL_CALLING=0 \
    -v "$CACHE":/root/.cache/huggingface -v "$(pwd)":/templates:ro \
    "$IMAGE" \
    serve "$1" --port 8000 --seed 0 --dtype auto --gpu-memory-utilization 0.85 --moe-backend triton \
        --enable-prefix-caching --return-tokens-as-token-ids \
        --tool-parser-plugin /opt/gpt_oss_text_tool_parser.py --enable-auto-tool-choice --tool-call-parser gpt_oss_text \
        --chat-template /templates/gpt-oss-harmony.jinja \
        --reasoning-parser-plugin /opt/gpt_oss_reasoning_parser.py --reasoning-parser openai_gptoss
echo "serving $1: docker logs -f oqed-serve"
