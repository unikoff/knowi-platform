FROM registry.k8s.io/kubectl:v1.37.3@sha256:82f06779a0dcd86225ffdb96c005418b9716093a39907a5ecf686d7a22e6b788 AS kubectl
FROM python@sha256:8523d6abeb48ceae0b7240d30c5808fc26cb79c1a635bacdf19cf3baecfbec07
USER root
RUN python -m pip uninstall -y pip
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY pool_manager.py pool_manager_parallel.py pool_supervisor.py pool_service.py /opt/preview-pool/
ENV HOME=/tmp
USER 10001:10001
WORKDIR /opt/preview-pool
CMD ["python", "/opt/preview-pool/pool_service.py"]
