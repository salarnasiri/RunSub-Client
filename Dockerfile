ARG DOCKER_CLI_IMAGE
ARG PYTHON_IMAGE
FROM ${DOCKER_CLI_IMAGE} AS cli
FROM ${PYTHON_IMAGE}
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /opt/runsub
COPY runsub_client /opt/runsub/runsub_client
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-B", "-m", "runsub_client.daemon", "--config", "/config/client.json"]
