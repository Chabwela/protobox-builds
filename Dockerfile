# The compile sandbox (ADR 0029): arduino-cli with the AVR, ESP32 and RP2040 cores and common libraries, baked in at
# build time so a build needs no network. Runs as an unprivileged user; worker.py starts it with --network none,
# a read-only filesystem and memory, CPU and process limits. Works on x86-64 (GitHub Actions, most PCs) and ARM64.
#
# Versions are pinned here. They are build arguments so a newer core can be tried without editing the file:
#   docker build --build-arg ESP32_CORE=3.0.7 -t protobox-compile .
# setup.sh compiles Blink for every board after building; a version that does not exist fails there, loudly.
FROM debian:bookworm-slim

ARG ARDUINO_CLI_VERSION=1.1.1
ARG AVR_CORE=1.8.6
ARG ESP32_CORE=3.0.7
ARG RP2040_CORE=4.3.1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl python3 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 builder

RUN curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh \
      | BINDIR=/usr/local/bin sh -s "${ARDUINO_CLI_VERSION}"

USER builder
WORKDIR /home/builder
ENV ARDUINO_UPDATER_ENABLE_NOTIFICATION=false \
    ARDUINO_BUILD_CACHE_PATH=/tmp/arduino-cache

RUN arduino-cli config init \
 && arduino-cli config add board_manager.additional_urls \
      https://espressif.github.io/arduino-esp32/package_esp32_index.json \
      https://github.com/earlephilhower/arduino-pico/releases/download/global/package_rp2040_index.json \
 && arduino-cli core update-index \
 && arduino-cli core install "arduino:avr@${AVR_CORE}" \
 && arduino-cli core install "esp32:esp32@${ESP32_CORE}" \
 && arduino-cli core install "rp2040:rp2040@${RP2040_CORE}" \
 && rm -rf /home/builder/.arduino15/staging

# Libraries: every pinned version in its own folder, checked against its SHA-256 (ADR 0031). None is installed
# globally, so a build sees only the versions its project locked; a newer version here never changes old builds.
COPY --chown=builder libraries.py libraries.txt libraries.lock.json /home/builder/pb/
RUN python3 /home/builder/pb/libraries.py install /home/builder/protobox-libs

# The ESP32 core runs esptool.py with the system Python on Linux, and esptool needs pyserial even to make a .bin
# (found on the first real ESP32 build, 2026-12-22: "No module named 'serial'"). Its own layer, after the cores, so
# adding it did not re-download the toolchains.
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-serial \
 && rm -rf /var/lib/apt/lists/*
USER builder

# ESP32 test runs (ADR 0034): Espressif's QEMU (GPL-2.0, run as a separate program) boots the build's merged flash
# image with no network and a time limit, and the worker keeps what it printed on its serial port. Pinned by version
# and SHA-256 like the libraries; nothing is downloaded when a build runs.
ARG QEMU_ESP=esp-develop-9.2.2-20261109
ARG QEMU_ESP_FILE=esp_develop_9.2.2_20261109
ARG QEMU_ESP_SHA_X86_64=fbc3bffa9fa71192847969a627a584aabe2e86d85bed4902a096ff06c2b8a815
ARG QEMU_ESP_SHA_AARCH64=dad4a8f44b5649b1f110963d479a77edb0ad2484cde79403e3a19c50efdd5281
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends xz-utils libglib2.0-0 libpixman-1-0 libslirp0 libgcrypt20 libsdl2-2.0-0 \
 && rm -rf /var/lib/apt/lists/* \
 && arch="$(uname -m)" \
 && case "$arch" in x86_64) sha="$QEMU_ESP_SHA_X86_64" ;; aarch64) sha="$QEMU_ESP_SHA_AARCH64" ;; *) exit 1 ;; esac \
 && curl -fsSL -o /tmp/qemu.tar.xz \
      "https://github.com/espressif/qemu/releases/download/${QEMU_ESP}/qemu-xtensa-softmmu-${QEMU_ESP_FILE}-${arch}-linux-gnu.tar.xz" \
 && echo "$sha  /tmp/qemu.tar.xz" | sha256sum -c - \
 && mkdir -p /opt/qemu-esp && tar -xJf /tmp/qemu.tar.xz -C /opt/qemu-esp --strip-components=1 && rm /tmp/qemu.tar.xz \
 && /opt/qemu-esp/bin/qemu-system-xtensa --version
USER builder

# Builds run with a read-only filesystem; arduino-cli still creates its downloads folder on start, so point it at
# the writable /tmp (found on the first real build, 2026-12-22: "mkdir .arduino15/staging: read-only file system").
ENV ARDUINO_DIRECTORIES_DOWNLOADS=/tmp/arduino-downloads

# ESP32 test-run inputs (ADR 0036): the ESP32 core's own Xtensa gdb (installed with the core above) needs the Python
# runtime library to run its scripts. It steers what the program reads from its input pins; nothing else uses it.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libpython3.11 && rm -rf /var/lib/apt/lists/* \
 && /home/builder/.arduino15/packages/esp32/tools/xtensa-esp-elf-gdb/12.1_20231023/bin/xtensa-esp32-elf-gdb \
      --batch -ex "python print('gdb python ok')"
COPY esp32_inputs.py esp32_parts.py /opt/protobox/
USER builder
