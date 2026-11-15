# Build from the repository root: docker build -f samples/camera-sim/Dockerfile .
# This installs the SDK from this checkout; outside it, install
# git+https://github.com/Newboot-io/superset-module-sdk-py@v0.1.0 instead.
# The frames are baked in here: nothing is fetched at run time.
FROM --platform=linux/amd64 python:3.12-alpine@sha256:5789aa194f757888f41fa3d48e14b6feaa1b57c0af0b56fcb1372d6474d3bff0 AS wheel
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

# Builder only: fetches the frames frames.json pins and checks each by size and sha256.
FROM --platform=linux/amd64 python:3.12-alpine@sha256:5789aa194f757888f41fa3d48e14b6feaa1b57c0af0b56fcb1372d6474d3bff0 AS frames
WORKDIR /build
COPY samples/camera-sim/playlist.py samples/camera-sim/fetch_frames.py samples/camera-sim/frames.json ./
RUN PYTHONDONTWRITEBYTECODE=1 python fetch_frames.py frames.json /frames && cp frames.json /frames/
# The dataset's attribution and licence notes (CC-BY-4.0), from the same pinned revision.
ARG DATASET=https://huggingface.co/datasets/Dayeer/corrosion-bi3q3/resolve/fcb315ccdf5a9b630298527b494d9bb8a2cea8d4
ADD --chmod=644 --checksum=sha256:ceb9ae9931092a2dea730769cc8d69205822a784e946977840cb2ba06dee0eeb ${DATASET}/README.md /frames/DATASET_CARD.md
ADD --chmod=644 --checksum=sha256:7821dcbff9e376c39be0b1b4a63f0cfb08786ef6402678deb04db8f5b910b509 ${DATASET}/README.dataset.txt /frames/README.dataset.txt
ADD --chmod=644 --checksum=sha256:f153c1056daf22f97f7432fa53b473014592654c422b79325eb8f6538fe2729f ${DATASET}/README.roboflow.txt /frames/README.roboflow.txt

FROM --platform=linux/amd64 python:3.12-alpine@sha256:5789aa194f757888f41fa3d48e14b6feaa1b57c0af0b56fcb1372d6474d3bff0
WORKDIR /app
COPY samples/camera-sim/requirements.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY --from=wheel /wheels /wheels
RUN pip install --no-cache-dir --no-deps /wheels/*.whl
COPY --from=frames /frames /frames
COPY samples/camera-sim/playlist.py samples/camera-sim/camera_sim.py ./
# The superset runs a module as uid 10001 on a read-only file system.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8080
CMD ["python", "camera_sim.py"]
