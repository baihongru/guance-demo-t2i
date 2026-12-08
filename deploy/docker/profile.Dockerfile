ARG GO_IMAGE
ARG RUNTIME_IMAGE
ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE} AS assets
COPY scripts/download_perfetto.py /download_perfetto.py
COPY .runtime/cache/perfetto/ /perfetto-cache/
RUN python /download_perfetto.py --dest /perfetto --cache /perfetto-cache

FROM ${GO_IMAGE} AS build
ARG GOPROXY=https://proxy.golang.org,direct
ENV GOPROXY=${GOPROXY} GOTOOLCHAIN=local
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd/profile ./cmd/profile
COPY internal ./internal
COPY contracts ./contracts
RUN go mod verify && CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags="-s -w" -o /profile ./cmd/profile

FROM ${RUNTIME_IMAGE}
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /profile /profile
COPY --from=assets /perfetto /opt/perfetto
USER 65532:65532
EXPOSE 8081
ENTRYPOINT ["/profile"]
