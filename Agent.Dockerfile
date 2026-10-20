ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
WORKDIR /opt/runsub
COPY runsub_client/agent.py /opt/runsub/agent.py
USER 65532:65532
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-B", "/opt/runsub/agent.py"]
