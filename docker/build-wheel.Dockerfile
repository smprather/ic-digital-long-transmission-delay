# RHEL 8.10-compatible wheel builder base image.
#
#   scripts/build-wheel-el8.sh
#
# AlmaLinux 8.10 provides glibc 2.28, so anything linked here cannot require
# newer glibc symbols. The Rust toolchain, CPython, and maturin are
# bind-mounted read-only by the host script (they are known to run on
# glibc 2.28); only the C compiler comes from the image, for zstd-sys.
FROM almalinux:8.10

RUN dnf install -y gcc make perl tar gzip zlib-devel \
    && dnf clean all

RUN useradd -m builder

USER builder
WORKDIR /tmp/build
CMD ["/bin/bash", "/src/docker/build-wheel-in-container.sh"]
