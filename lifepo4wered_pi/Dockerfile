ARG BUILD_VERSION=dev
FROM ghcr.io/home-assistant/base@sha256:93ef607824e3f27e868f11b10938283a98bf880ed57bcf8eaa81c6c2d521f6f5 AS build

ARG ALPINE_REPOSITORY=https://dl-cdn.alpinelinux.org/alpine/v3.24
ENV LIFEPO4WERED_SOURCE_URL=https://github.com/xorbit/LiFePO4wered-Pi.git \
  LIFEPO4WERED_SOURCE_REVISION=25e816145910af7cced5b8f2c61cb4512b8f2263

COPY patches/lifepo4wered-daemon-supervisor-shutdown.patch /tmp/lifepo4wered-daemon-supervisor-shutdown.patch
COPY apk-packages.lock /usr/share/lifepo4wered-apk-packages.lock

RUN set -eu; \
    apk_arch="$(apk --print-arch)"; \
    case "${apk_arch}" in x86_64|aarch64) ;; *) echo "Unsupported APK architecture: ${apk_arch}" >&2; exit 1 ;; esac; \
    awk -v target_arch="${apk_arch}" '$1 == target_arch { print $2, $3, $4, $5 }' /usr/share/lifepo4wered-apk-packages.lock > /tmp/required-apks; \
    test -s /tmp/required-apks; \
    mkdir -p /tmp/verified-apks; \
    while read -r stage repository filename sha256; do \
      artifact="/tmp/verified-apks/${filename}"; \
      echo "Downloading ${repository}/${apk_arch}/${filename}"; \
      wget -q -O "${artifact}" "${ALPINE_REPOSITORY}/${repository}/${apk_arch}/${filename}"; \
      echo "${sha256}  ${artifact}" | sha256sum -c -; \
    done < /tmp/required-apks; \
    apk add --no-network /tmp/verified-apks/*.apk; \
    git init /tmp/lifepo4wered-src; \
    git -C /tmp/lifepo4wered-src remote add origin "${LIFEPO4WERED_SOURCE_URL}"; \
    git -C /tmp/lifepo4wered-src fetch --depth 1 origin "${LIFEPO4WERED_SOURCE_REVISION}"; \
    git -C /tmp/lifepo4wered-src checkout --detach FETCH_HEAD; \
    test "$(git -C /tmp/lifepo4wered-src rev-parse HEAD)" = "${LIFEPO4WERED_SOURCE_REVISION}"; \
    patch -d /tmp/lifepo4wered-src -p1 < /tmp/lifepo4wered-daemon-supervisor-shutdown.patch; \
    make -C /tmp/lifepo4wered-src build/lifepo4wered-cli build/lifepo4wered-daemon USE_SYSTEMD=0; \
    install -d /usr/local/bin /usr/local/sbin; \
    install -m 0755 /tmp/lifepo4wered-src/build/lifepo4wered-cli /usr/local/bin/lifepo4wered-cli; \
    install -m 0755 /tmp/lifepo4wered-src/build/lifepo4wered-daemon /usr/local/sbin/lifepo4wered-daemon

FROM ghcr.io/home-assistant/base@sha256:93ef607824e3f27e868f11b10938283a98bf880ed57bcf8eaa81c6c2d521f6f5

ARG BUILD_VERSION

LABEL \
  io.hass.version="${BUILD_VERSION}" \
  io.hass.type="app" \
  io.hass.arch="aarch64|amd64"

COPY apk-packages.lock /usr/share/lifepo4wered-apk-packages.lock
COPY --from=build /tmp/verified-apks /tmp/verified-apks
COPY --from=build /usr/local/bin/lifepo4wered-cli /usr/local/bin/lifepo4wered-cli
COPY --from=build /usr/local/sbin/lifepo4wered-daemon /usr/local/sbin/lifepo4wered-daemon

RUN set -eu; \
    apk_arch="$(apk --print-arch)"; \
    case "${apk_arch}" in x86_64|aarch64) ;; *) echo "Unsupported APK architecture: ${apk_arch}" >&2; exit 1 ;; esac; \
    set -- $(awk -v target_arch="${apk_arch}" '$1 == target_arch && $2 == "runtime" { print "/tmp/verified-apks/" $4 }' /usr/share/lifepo4wered-apk-packages.lock); \
    test "$#" -gt 0; \
    apk add --no-network "$@"; \
    rm -rf /tmp/verified-apks

COPY app/lifepo4wered_bridge.py /usr/local/bin/lifepo4wered_bridge.py
COPY app/lifepo4wered_settings.py /usr/local/bin/lifepo4wered_settings.py
COPY app/lifepo4wered_host_shutdown.sh /usr/local/sbin/lifepo4wered-host-shutdown
COPY app/lifepo4wered_host_state.py /usr/local/bin/lifepo4wered_host_state.py
COPY app/lifepo4wered_lifecycle.py /usr/local/bin/lifepo4wered_lifecycle.py
COPY app/lifepo4wered_supervisor.py /usr/local/bin/lifepo4wered_supervisor.py
COPY app/lifepo4wered_transition.py /usr/local/bin/lifepo4wered_transition.py
COPY run.sh /run.sh

RUN chmod a+x /run.sh /usr/local/bin/lifepo4wered_bridge.py /usr/local/bin/lifepo4wered_lifecycle.py /usr/local/bin/lifepo4wered_supervisor.py /usr/local/sbin/lifepo4wered-host-shutdown

CMD [ "/run.sh" ]
