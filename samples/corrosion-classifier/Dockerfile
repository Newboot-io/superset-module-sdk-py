# Build from the repository root: docker build -f samples/corrosion-classifier/Dockerfile .
# This installs the SDK from this checkout; outside it, install
# git+https://github.com/Newboot-io/superset-module-sdk-py@v0.1.0 instead.
# Everything the module needs is baked in here: nothing is fetched at run time.
FROM --platform=linux/amd64 python:3.12-alpine@sha256:5789aa194f757888f41fa3d48e14b6feaa1b57c0af0b56fcb1372d6474d3bff0 AS wheel
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

# Builder only: PyTorch and transformers export the image encoder to ONNX and embed the labels.
# None of it reaches the runtime image.
FROM --platform=linux/amd64 python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS model
WORKDIR /build
COPY samples/corrosion-classifier/build-requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r build-requirements.txt
# google/siglip-base-patch16-224 (Apache-2.0), pinned by revision; each file checked by sha256.
ARG SIGLIP=https://huggingface.co/google/siglip-base-patch16-224/resolve/7fd15f0689c79d79e38b1c2e2e2370a7bf2761ed
ADD --checksum=sha256:cd85b3d28829722820bcb89a2cfbb4160e55fd359249a3044da724166a8d9688 ${SIGLIP}/config.json siglip/config.json
ADD --checksum=sha256:2c63cb7d1f2e95ba501893cbb8faeb4ea9a3af295498d35097126228659c2af8 ${SIGLIP}/model.safetensors siglip/model.safetensors
ADD --checksum=sha256:d11ccb80f15d358a11bdb070e92e2d889005874b7db15823d5f10d9b2533b14a ${SIGLIP}/preprocessor_config.json siglip/preprocessor_config.json
ADD --checksum=sha256:86c231c4a7bf0ee2435295413ad5c7cf567c9426f00b79711ce8eda884b7a8d3 ${SIGLIP}/README.md siglip/README.md
ADD --checksum=sha256:2b6a1ff67a27e0df9ac0c7d93250fc0d87431c7b366b3d5669217104f9088a26 ${SIGLIP}/special_tokens_map.json siglip/special_tokens_map.json
ADD --checksum=sha256:1e5036bed065526c3c212dfbe288752391797c4bb1a284aa18c9a0b23fcaf8ec ${SIGLIP}/spiece.model siglip/spiece.model
ADD --checksum=sha256:d6423dae508cc3a129d22ea443841c111832a1a73125b8f25ea8736951698bcb ${SIGLIP}/tokenizer_config.json siglip/tokenizer_config.json
COPY samples/corrosion-classifier/scoring.py samples/corrosion-classifier/providers.py samples/corrosion-classifier/onnx_model.py samples/corrosion-classifier/export_model.py ./
RUN HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 python export_model.py siglip /opt/model \
    && install -m 644 siglip/README.md /opt/model/MODEL_CARD.md
COPY LICENSE /opt/model/LICENSE

# Runtime: ONNX Runtime's GPU build (CUDA 12) and only the CUDA libraries it loads (cuDNN, cuBLAS,
# cuFFT, cuRAND, NVRTC, the CUDA runtime), as NVIDIA's pip wheels pinned by hash, rather than an
# nvidia/cuda base image that carries every CUDA library. The NVIDIA container runtime mounts the
# driver (libcuda) at run time; without it the model runs on the CPU (providers.py).
FROM --platform=linux/amd64 python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
WORKDIR /app
COPY samples/corrosion-classifier/requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
# The CUDA provider finds the wheels' libraries here (they are not on the default search path).
ARG NVIDIA_LIBS=/usr/local/lib/python3.12/site-packages/nvidia
ENV LD_LIBRARY_PATH=${NVIDIA_LIBS}/cublas/lib:${NVIDIA_LIBS}/cuda_nvrtc/lib:${NVIDIA_LIBS}/cuda_runtime/lib:${NVIDIA_LIBS}/cudnn/lib:${NVIDIA_LIBS}/cufft/lib:${NVIDIA_LIBS}/curand/lib:${NVIDIA_LIBS}/nvjitlink/lib
COPY --from=wheel /wheels /wheels
RUN pip install --no-cache-dir --no-deps /wheels/*.whl
COPY --from=model /opt/model /opt/model
COPY samples/corrosion-classifier/scoring.py samples/corrosion-classifier/providers.py samples/corrosion-classifier/onnx_model.py samples/corrosion-classifier/corrosion_classifier.py ./
# The superset runs a module as uid 10001 on a read-only file system.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8080
CMD ["python", "corrosion_classifier.py"]
