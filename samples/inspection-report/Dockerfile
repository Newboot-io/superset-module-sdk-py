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

# llama.cpp b12723, server with CUDA 12.8 (Gemma 4 support), pinned by digest.
FROM --platform=linux/amd64 ghcr.io/ggml-org/llama.cpp@sha256:76412d93bf5e929d6e8552039817b4216dff678c8451cbaebb2c22c80a4f0cfc
# Gemma 4 E4B instruction-tuned, Q4_0 (~4.28 GiB), pinned by revision and checked by sha256
# (Apache 2.0: GEMMA_NOTICE.txt).
# The notice first: it creates /models as a readable folder (ADD --chmod would apply to it too).
COPY samples/inspection-report/GEMMA_NOTICE.txt /models/NOTICE
ADD --chmod=644 --checksum=sha256:a555b900214b477d8880e7832e0b8925e139b0159640036b09fe472b6f2097f2 https://huggingface.co/ggml-org/gemma-4-E4B-it-GGUF/resolve/8903cb408c7df39cde2ed15fac397e6d7be92951/gemma-4-E4B-it-Q4_0.gguf /models/gemma-4-E4B-it-Q4_0.gguf
COPY --from=python /opt/python /opt/python
WORKDIR /module
COPY samples/inspection-report/window_rule.py samples/inspection-report/reporting.py samples/inspection-report/llama_server.py samples/inspection-report/inspection_report.py ./
# The base image points its own entrypoint at 0.0.0.0:8080; the module starts llama-server on
# 127.0.0.1:8081 itself, and its health check (Docker's, unused by Kubernetes) is dropped.
ENV INSPECTION_LIVE_STATUS=1 LLAMA_ARG_HOST=127.0.0.1 LLAMA_ARG_PORT=8081 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/python PYTHONUNBUFFERED=1
HEALTHCHECK NONE
# The superset runs a module as uid 10001 on a read-only file system.
USER 10001
EXPOSE 8080
ENTRYPOINT ["python3", "inspection_report.py"]
CMD []
