FROM nginx:alpine

ADD https://github.com/mainsail-crew/mainsail/releases/latest/download/mainsail.zip /tmp/mainsail.zip

RUN apk add --no-cache unzip \
    && unzip -qo /tmp/mainsail.zip -d /usr/share/nginx/html \
    && rm /tmp/mainsail.zip

COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 8086
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD wget -qO- http://127.0.0.1:8086/ >/dev/null 2>&1 || exit 1
