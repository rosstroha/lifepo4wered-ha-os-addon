ARG BUILD_VERSION=dev
FROM ghcr.io/home-assistant/base:latest

ARG BUILD_VERSION

LABEL \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.type="app" \
  io.hass.arch="aarch64|armv7|armhf|amd64"

COPY patches/lifepo4wered-daemon-supervisor-shutdown.patch /tmp/lifepo4wered-daemon-supervisor-shutdown.patch

RUN apk add --no-cache \
    curl \
    dbus \
    i2c-tools \
    py3-paho-mqtt \
    py3-websockets \
    python3 \
  && apk add --no-cache --virtual .build-deps \
    build-base \
    git \
    linux-headers \
    patch \
  && git clone --depth 1 \
    https://github.com/xorbit/LiFePO4wered-Pi.git \
    /tmp/lifepo4wered-src \
  && patch -d /tmp/lifepo4wered-src -p1 < /tmp/lifepo4wered-daemon-supervisor-shutdown.patch \
  && make -C /tmp/lifepo4wered-src build/lifepo4wered-cli build/lifepo4wered-daemon USE_SYSTEMD=0 \
  && install -d /usr/local/bin /usr/local/sbin \
  && install -m 0755 /tmp/lifepo4wered-src/build/lifepo4wered-cli /usr/local/bin/lifepo4wered-cli \
  && install -m 0755 /tmp/lifepo4wered-src/build/lifepo4wered-daemon /usr/local/sbin/lifepo4wered-daemon \
  && rm -rf /tmp/lifepo4wered-src \
  && apk del .build-deps

COPY app/lifepo4wered_bridge.py /usr/local/bin/lifepo4wered_bridge.py
COPY app/lifepo4wered_host_shutdown.sh /usr/local/sbin/lifepo4wered-host-shutdown
COPY app/lifepo4wered_lifecycle.py /usr/local/bin/lifepo4wered_lifecycle.py
COPY run.sh /run.sh

RUN chmod a+x /run.sh /usr/local/bin/lifepo4wered_bridge.py /usr/local/bin/lifepo4wered_lifecycle.py /usr/local/sbin/lifepo4wered-host-shutdown

CMD [ "/run.sh" ]
