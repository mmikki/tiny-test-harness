# Test environment: Python, Mosquitto and the project's dependencies.
# Run tests with scripts/podman-test.sh, which mounts the repository at /work.
# The Python version can be chosen: --build-arg PYTHON=3.11 (CI tests 3.11 to 3.13).
ARG PYTHON=3.13
FROM docker.io/library/python:${PYTHON}-slim-trixie

# Tests start their own brokers, so the Mosquitto service is never started.
#
# Ubuntu hosts have an AppArmor profile for /usr/sbin/mosquitto, which also
# applies inside containers. It allows only the packaged service's fixed paths,
# so a test broker could not read its own configuration and certificates. The
# profile is attached by path, so tests run a copy at another path instead.
#
# SoftHSM2 is a software PKCS#11 token, pkcs11-provider lets OpenSSL use keys in
# it, and OpenSC's pkcs11-tool deletes token keys. The sensor gateway uses them
# when its keys are kept in a token (key_storage "pkcs11").
#
# TpmToken (tpm.py) runs a TPM 2.0 in software: swtpm, tpm2-abrmd on a D-Bus
# session bus, tpm2-pkcs11 with its tpm2_ptool, and tpm2-tools.
RUN apt-get update \
    && apt-get install -y --no-install-recommends mosquitto openssl softhsm2 pkcs11-provider opensc \
       swtpm tpm2-tools libtpm2-pkcs11-1 libtpm2-pkcs11-tools libtss2-tcti-swtpm0t64 \
       tpm2-abrmd libtss2-tcti-tabrmd0 dbus-daemon \
    && rm -rf /var/lib/apt/lists/* \
    && cp /usr/sbin/mosquitto /usr/local/bin/mosquitto-test

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /work
COPY pyproject.toml ./
COPY src ./src
# Editable install: the mounted repository's src/ replaces the copy above.
# ruff by its version: a newer one can format otherwise or find more, in a change that has nothing to do with it.
RUN pip install --no-cache-dir -e '.[test,gateway]' ruff==0.17.8

CMD ["python", "-m", "pytest"]
