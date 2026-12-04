# Test environment: Python, Mosquitto and the project's dependencies.
# Run tests with scripts/podman-test.sh, which mounts the repository at /work.
FROM docker.io/library/python:3.13-slim-trixie

# Tests start their own brokers, so the Mosquitto service is never started.
#
# Ubuntu hosts have an AppArmor profile for /usr/sbin/mosquitto, which also
# applies inside containers. It allows only the packaged service's fixed paths,
# so a test broker could not read its own configuration and certificates. The
# profile is attached by path, so tests run a copy at another path instead.
RUN apt-get update \
    && apt-get install -y --no-install-recommends mosquitto \
    && rm -rf /var/lib/apt/lists/* \
    && cp /usr/sbin/mosquitto /usr/local/bin/mosquitto-test

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /work
COPY pyproject.toml ./
COPY src ./src
# Editable install: the mounted repository's src/ replaces the copy above.
RUN pip install --no-cache-dir -e '.[test,gateway]'

CMD ["python", "-m", "pytest"]
