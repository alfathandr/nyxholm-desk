# syntax=docker/dockerfile:1.7
# Gateway image: static Go binary on distroless, non-root, read-only filesystem at runtime.
FROM golang:1.27.4-bookworm AS build
WORKDIR /src/apps/gateway
COPY apps/gateway/go.mod apps/gateway/go.sum ./
RUN go mod download
COPY apps/gateway ./
ARG VERSION=dev
RUN CGO_ENABLED=0 GOFLAGS=-trimpath go build -ldflags "-s -w" -o /out/gateway ./cmd/gateway

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/gateway /gateway
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/gateway"]
