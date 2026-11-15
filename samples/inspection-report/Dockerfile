# Build from the repository root: docker build -f samples/inspection-report/Dockerfile .
# This installs the SDK from this checkout; outside it, install
# git+https://github.com/Newboot-io/superset-module-sdk-py@v0.1.0 instead.
# The model is baked in here: nothing is fetched at run time.
FROM --platform=linux/amd64 python:3.12-alpine@sha256:5789aa194f757888f41fa3d48e14b6feaa1b57c0af0b56fcb1372d6474d3bff0 AS wheel
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

# The module's Python packages (pure Python), installed into one folder for the runtime's own
# Python 3.12 (Ubuntu 24.04's, in the llama.cpp image).
FROM --platform=linux/amd64 python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS python
COPY samples/inspection-report/requirements.txt /src/
COPY --from=wheel /wheels /wheels
RUN pip install --no-cache-dir --require-hashes --target /opt/python -r /src/requirements.txt \
    && pip install --no-cache-dir --no-deps --target /opt/python /wheels/*.whl

# llama.cpp b11681, server with CUDA 12.8, pinned by digest.
FROM --platform=linux/amd64 ghcr.io/ggml-org/llama.cpp@sha256:53bec65a6120e8ab8cb76af725c3b05a7f098b5308c96e5d9f8dad98f1f1f639
# Gemma 3 4B instruction-tuned, Q4_K_M, pinned by revision and checked by sha256 (Gemma Terms of
# Use: GEMMA_NOTICE.txt).
# The notice first: it creates /models as a readable folder (ADD --chmod would apply to it too).
COPY samples/inspection-report/GEMMA_NOTICE.txt /models/NOTICE
ADD --chmod=644 --checksum=sha256:882e8d2db44dc554fb0ea5077cb7e4bc49e7342a1f0da57901c0802ea21a0863 https://huggingface.co/ggml-org/gemma-3-4b-it-GGUF/resolve/d0976223747697cb51e056d85c532013931fe52e/gemma-3-4b-it-Q4_K_M.gguf /models/gemma-3-4b-it-Q4_K_M.gguf
COPY --from=python /opt/python /opt/python
WORKDIR /module
COPY samples/inspection-report/window_rule.py samples/inspection-report/reporting.py samples/inspection-report/llama_server.py samples/inspection-report/inspection_report.py ./
# The base image points its own entrypoint at 0.0.0.0:8080; the module starts llama-server on
# 127.0.0.1:8081 itself, and its health check (Docker's, unused by Kubernetes) is dropped.
ENV LLAMA_ARG_HOST=127.0.0.1 LLAMA_ARG_PORT=8081 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/python PYTHONUNBUFFERED=1
HEALTHCHECK NONE
# The superset runs a module as uid 10001 on a read-only file system.
USER 10001
EXPOSE 8080
ENTRYPOINT ["python3", "inspection_report.py"]
CMD []
