FROM golang:1.26-bookworm@sha256:ea47ee45f1284d60f9cc09cb2c3bb4f508c256b640bd8bb30342ff13d1adcb52 AS kubectl
WORKDIR /src
# The 1.37 maintenance branch contains the x/net fix ahead of the next patch release.
ADD https://github.com/kubernetes/kubernetes.git#5a96133c2e5723ce1e56fe14b0beebe597be36e3 /src
RUN CGO_ENABLED=0 GOWORK=off GOPROXY=off go build -mod=vendor -trimpath \
    -ldflags '-X k8s.io/component-base/version.gitMajor=1 -X k8s.io/component-base/version.gitMinor=37 -X k8s.io/component-base/version.gitVersion=v1.37.4-alpha.0+5a96133 -X k8s.io/component-base/version.gitCommit=5a96133c2e5723ce1e56fe14b0beebe597be36e3' \
    -o /bin/kubectl ./cmd/kubectl \
    && /bin/kubectl version --client
FROM python@sha256:8523d6abeb48ceae0b7240d30c5808fc26cb79c1a635bacdf19cf3baecfbec07
USER root
RUN python -m pip uninstall -y pip
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY pool_manager.py pool_manager_parallel.py pool_supervisor.py pool_service.py /opt/preview-pool/
ENV HOME=/tmp
USER 10001:10001
WORKDIR /opt/preview-pool
CMD ["python", "/opt/preview-pool/pool_service.py"]
