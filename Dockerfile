# Use a small Python 3.12 base image
FROM python:3.12-slim

# Prevent Python from writing .pyc files and force stdout/stderr flushing.
# Unbuffered matters here: a full import runs for hours and the log is the
# only progress indicator.
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# --updated-within-days compares against PRETOOLS' `last_updated_at`, which the
# upstream ETL writes as a local naive timestamp. The cutoff is built from
# datetime.now(), so the container has to agree with the ETL host about what
# local time is. Override at run time with -e TZ=... if that host moves.
ENV TZ=Europe/Madrid
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# Application code lives here and stays read-only at run time.
WORKDIR /app

# Install dependencies first to take advantage of Docker layer caching
COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Copy the rest of the project (see .dockerignore: source only, no secrets,
# no state files)
COPY . .

# The importer runs unprivileged. Fixed uid/gid so a bind-mounted host state
# directory can be chowned to a known owner.
RUN groupadd --gid 1000 importer \
    && useradd --uid 1000 --gid 1000 --create-home importer \
    && mkdir -p /data \
    && chown importer:importer /data

# All four state files (listing cache, windowed listing cache, import cache,
# run log) default to relative paths, so running from /data puts them on the
# volume without passing any flags. A full pass is ~11k repositories and most
# of a day; without this, an interrupted run loses its cache and --resume has
# nothing to resume from.
VOLUME ["/data"]
WORKDIR /data

USER importer

# ENTRYPOINT rather than CMD so flags append:
#   docker run --rm --env-file .env -v gh-importer-state:/data IMAGE --resume
ENTRYPOINT ["python", "/app/main.py"]
CMD []
