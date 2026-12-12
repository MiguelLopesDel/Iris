# One image definition for both runtime profiles:
#   docker build .                             -> CPU image
#   docker build --build-arg IRIS_PROFILE=cuda . -> NVIDIA image (CUDA 13 from pip wheels;
#                                                 the host only needs driver >= 580)
# SQLite built from its own release, with the options Debian builds it with.
# The base image's SQLite (3.46) cannot read an expression column from an index
# alone, so opening a library read its whole table instead of the small index
# made for it (core/search_engine._LOADED_FROM): seconds per library on a hard
# disk. 3.47 is the first that can.
FROM python:3.13-slim AS sqlite
ARG SQLITE_YEAR=2026
ARG SQLITE_VERSION=3550000
# SHA3-256 as published on https://www.sqlite.org/download.html
ARG SQLITE_SHA3_256=21ba795069fe2197759d1622c281c299e1953c6640c327bc5604e2b0a8367a27
RUN apt-get update && apt-get install -y --no-install-recommends curl gcc libc6-dev make \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSLo /tmp/sqlite.tar.gz "https://www.sqlite.org/${SQLITE_YEAR}/sqlite-autoconf-${SQLITE_VERSION}.tar.gz" \
    && python -c "import hashlib, sys; digest = hashlib.sha3_256(open('/tmp/sqlite.tar.gz', 'rb').read()).hexdigest(); sys.exit(digest != '${SQLITE_SHA3_256}')" \
    && tar -xzf /tmp/sqlite.tar.gz -C /tmp \
    && cd "/tmp/sqlite-autoconf-${SQLITE_VERSION}" \
    && CFLAGS="-O2 -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_DBSTAT_VTAB \
        -DSQLITE_ENABLE_DBPAGE_VTAB -DSQLITE_ENABLE_STMTVTAB -DSQLITE_ENABLE_FTS3 \
        -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS3_TOKENIZER -DSQLITE_ENABLE_FTS4 \
        -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_MATH_FUNCTIONS \
        -DSQLITE_ENABLE_UNLOCK_NOTIFY -DSQLITE_ENABLE_PREUPDATE_HOOK -DSQLITE_ENABLE_SESSION \
        -DSQLITE_ENABLE_LOAD_EXTENSION -DSQLITE_SECURE_DELETE -DSQLITE_SOUNDEX -DSQLITE_USE_URI=1 \
        -DSQLITE_LIKE_DOESNT_MATCH_BLOBS -DSQLITE_ALLOW_ROWID_IN_VIEW -DSQLITE_MAX_SCHEMA_RETRY=25 \
        -DSQLITE_MAX_VARIABLE_NUMBER=250000" \
       ./configure --prefix=/usr/local --disable-static \
    && make -j"$(nproc)" \
    && make install

FROM python:3.13-slim

ARG IRIS_PROFILE=cpu
# The published image runs as 1000:1000 by default; docker-compose.yml overrides
# the user at run time with IRIS_UID/IRIS_GID so bind-mounted data/ stays owned
# by the host account.
ARG IRIS_UID=1000
ARG IRIS_GID=1000
WORKDIR /app

# ffmpeg: video/audio decoding. libchromaprint-tools: fpcalc for audio
# duplicate detection. libcairo2: SVG rasterisation through cairosvg.
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libchromaprint-tools \
    libcairo2 \
    libglib2.0-0 \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# /usr/local/lib comes before the system's in the loader's search, so Python's
# sqlite3 module loads this one; the build fails if it does not.
COPY --from=sqlite /usr/local/lib/libsqlite3.so* /usr/local/lib/
RUN ldconfig \
    && python -c "import sqlite3, sys; sys.exit(sqlite3.sqlite_version_info < (3, 47, 0))"

COPY requirements.txt requirements-cuda.txt scripts/check_deps.py ./

# The locks pin the full graph with hashes and deliberately omit packages that
# would shadow opencv-python-headless / onnxruntime-gpu, hence --no-deps.
RUN case "$IRIS_PROFILE" in \
        cpu) lock=requirements.txt; check="" ;; \
        cuda) lock=requirements-cuda.txt; check="--cuda" ;; \
        *) echo "IRIS_PROFILE must be cpu or cuda" >&2; exit 1 ;; \
    esac \
    && pip install --no-cache-dir --no-deps --require-hashes -r "$lock" \
    && python check_deps.py $check \
    && rm check_deps.py

RUN groupadd --gid "$IRIS_GID" iris \
    && useradd --uid "$IRIS_UID" --gid iris --create-home --shell /usr/sbin/nologin iris

COPY --chown=iris:iris . .

# Model caches are named volumes. They are created world-writable so a container
# started with another --user can still download models into them.
RUN mkdir -p data media \
        /home/iris/.cache/huggingface /home/iris/.cache/whisper \
        /home/iris/.insightface /home/iris/.rapidocr \
    && chown -R iris:iris data media /home/iris \
    && chmod 1777 /home/iris /home/iris/.cache /home/iris/.cache/huggingface \
        /home/iris/.cache/whisper /home/iris/.insightface /home/iris/.rapidocr

# 8501: HTTP for browsers. 8443: HTTPS for devices, when IRIS_TLS is self or custom.
EXPOSE 8501 8443

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD curl -fsS http://localhost:8501/healthz || exit 1

# Recorded in every backup, so a backup says which Iris wrote it. Declared
# here, after every RUN: a build argument in scope changes the cache key of
# each RUN below it, and a new commit would then reinstall every dependency.
ARG IRIS_COMMIT=""
ENV PYTHONPATH=/app \
    IRIS_COMMIT=${IRIS_COMMIT} \
    HOME=/home/iris \
    HF_HOME=/home/iris/.cache/huggingface \
    XDG_CACHE_HOME=/home/iris/.cache \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility

USER iris

# HTTP for browsers, plus HTTPS for devices when IRIS_TLS asks for it (scripts/serve.py).
CMD ["python3", "scripts/serve.py"]
