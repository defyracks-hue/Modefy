FROM nvcr.io/nvidia/cuda:12.4.1-devel-ubuntu22.04

ARG PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_EXTRA_INDEX_URL=https://pypi.org/simple
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cu124
ARG TORCH_CUDA_ARCH_LIST="8.0;8.6;8.9;9.0"
ARG FLASH_ATTENTION_FORCE_BUILD=TRUE
ARG HI3D_REPO=https://github.com/hi3d-official/Hi3Dv1.0.git
ARG HI3D_REF=main
ARG HUNYUAN_REPO=https://github.com/Tencent-Hunyuan/Hunyuan3D-2.git
ARG HUNYUAN_REF=main
ARG BAKE_WEIGHTS=1

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL} \
    PIP_EXTRA_INDEX_URL=${PIP_EXTRA_INDEX_URL} \
    PIP_CONFIG_FILE=/dev/null \
    TORCH_CUDA_ARCH_LIST=${TORCH_CUDA_ARCH_LIST} \
    MAX_JOBS=64 \
    HI3D_HOST=0.0.0.0 \
    HI3D_PORT=8080 \
    HI3D_DATA_DIR=/data/hi3d-jobs \
    HI3D_COARSE_MODEL=tencent/Hunyuan3D-2mini \
    HI3D_COARSE_SUBFOLDER=hunyuan3d-dit-v2-mini-turbo \
    HI3D_DEVICE=cuda \
    HI3D_REMOVE_BACKGROUND=1 \
    HY3DGEN_MODELS=/root/.cache/hy3dgen \
    U2NET_HOME=/opt/u2net-models \
    TRITON_CACHE_DIR=/data/hi3d-jobs/triton-cache \
    HI3D_MODEL=/opt/hi3d-models/Hi3Dv1.0 \
    HI3D_DINO_MODEL=/root/.cache/hy3dgen/local/facebook/dinov2-large \
    HI3D_CLIP_MODEL=/root/.cache/hy3dgen/local/openai/clip-vit-large-patch14

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip python3-dev git ca-certificates openssh-server \
        build-essential ninja-build libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 \
    && rm -rf /var/lib/apt/lists/* \
    && ln -sf /usr/bin/python3 /usr/bin/python \
    && pip3 install --upgrade pip setuptools wheel

WORKDIR /opt

RUN git clone --depth 1 --branch "${HI3D_REF}" "${HI3D_REPO}" /opt/sparc3d
WORKDIR /opt/sparc3d

COPY constraints.txt /etc/sparc3d-constraints.txt
ENV PIP_CONSTRAINT=/etc/sparc3d-constraints.txt

RUN pip3 install --extra-index-url "${TORCH_INDEX_URL}" \
        torch==2.5.0+cu124 torchvision==0.20.0+cu124

ARG FLASH_ATTN_MAX_JOBS=64
RUN pip3 install packaging ninja psutil \
    && MAX_JOBS="${FLASH_ATTN_MAX_JOBS}" FLASH_ATTENTION_FORCE_BUILD="${FLASH_ATTENTION_FORCE_BUILD}" \
       pip3 install --no-build-isolation flash-attn==2.7.4.post1 \
    && pip3 install ".[inference,demo]"

RUN git clone --depth 1 --branch "${HUNYUAN_REF}" "${HUNYUAN_REPO}" /opt/Hunyuan3D-2 \
    && pip3 install -c /etc/sparc3d-constraints.txt einops diffusers opencv-python-headless pymeshlab onnxruntime==1.23.0 rembg==2.0.69 scikit-image tqdm pyyaml scipy==1.14.1 fast-simplification==0.2.0 \
    && pip3 install --no-deps -e /opt/Hunyuan3D-2

# Every model the server loads is baked here so a rented instance is not idle
# downloading ~15 GB on its first job: SPARC3D refinement, the coarse DiT, the
# DINOv2/CLIP conditioners and rembg's u2net. The ENV above points the server at
# the baked local paths.
COPY bake_weights.py /app/bake_weights.py
RUN if [ "${BAKE_WEIGHTS}" = "1" ]; then python3 /app/bake_weights.py; else echo "BAKE_WEIGHTS=${BAKE_WEIGHTS}: skipping the weight bake"; fi

WORKDIR /app
COPY server.py /app/server.py
COPY postprocess.py /app/postprocess.py
COPY modal_job.py /app/modal_job.py
COPY entrypoint.sh /app/entrypoint.sh
COPY warm_triton.py /app/warm_triton.py
COPY remote_start_hi3d.sh /app/remote_start_hi3d.sh
RUN chmod +x /app/entrypoint.sh /app/remote_start_hi3d.sh \
    && if [ "${BAKE_WEIGHTS}" = "1" ]; then python3 /app/bake_weights.py --verify; else echo "BAKE_WEIGHTS=${BAKE_WEIGHTS}: skipping the weight verify"; fi

EXPOSE 22 8080
VOLUME ["/data/hi3d-jobs", "/root/.cache/huggingface"]
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python3", "/app/server.py"]

# Debug/progress screen
COPY debug_server.py /app/debug_server.py


