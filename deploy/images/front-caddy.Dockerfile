# syntax=docker/dockerfile:1.7
# The SelfMCP Cloud front proxy (ADR 0104): stock Caddy plus the rate_limit handler
# (github.com/mholt/caddy-ratelimit). Built natively for the target CPU (Go cross-compiles;
# no emulation).
#   docker buildx build --platform linux/amd64 -f deploy/images/front-caddy.Dockerfile .
ARG CADDY_VERSION=2.10.2
FROM --platform=$BUILDPLATFORM caddy:${CADDY_VERSION}-builder-alpine AS build
ARG TARGETOS
ARG TARGETARCH
ARG RATELIMIT_VERSION=v0.1.0
RUN GOOS=$TARGETOS GOARCH=$TARGETARCH xcaddy build \
      --with github.com/mholt/caddy-ratelimit@${RATELIMIT_VERSION} --output /caddy

FROM caddy:${CADDY_VERSION}-alpine
COPY --from=build /caddy /usr/bin/caddy
