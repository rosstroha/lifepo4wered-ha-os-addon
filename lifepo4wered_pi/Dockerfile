ARG BUILD_VERSION=dev
FROM ghcr.io/home-assistant/base:latest

ARG BUILD_VERSION

LABEL \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.type="app" \
  io.hass.arch="aarch64|armv7|armhf|amd64"

RUN apk add --no-cache \
    py3-paho-mqtt \
    python3 \
  && apk add --no-cache --virtual .build-deps \
    build-base \
    git \
    linux-headers \
  && git clone --depth 1 \
    https://github.com/xorbit/LiFePO4wered-Pi.git \
    /tmp/lifepo4wered-src \
  && make -C /tmp/lifepo4wered-src build/lifepo4wered-cli USE_SYSTEMD=0 \
  && install -m 0755 /tmp/lifepo4wered-src/build/lifepo4wered-cli /usr/local/bin/lifepo4wered-cli \
  && rm -rf /tmp/lifepo4wered-src \
  && apk del .build-deps

COPY app/lifepo4wered_bridge.py /usr/local/bin/lifepo4wered_bridge.py
COPY run.sh /run.sh

RUN chmod a+x /run.sh /usr/local/bin/lifepo4wered_bridge.py

CMD [ "/run.sh" ]
