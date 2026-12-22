FROM python:3.13-slim

# nvidia-smi and libcuda are injected at run time by the NVIDIA container
# toolkit (compose: gpus: all, NVIDIA_DRIVER_CAPABILITIES=compute,utility).
# Add your own job dependencies here (for example: RUN pip install torch).
WORKDIR /app
COPY butlerd.py runjob.py gpuinfo.py butlerctl.py ./
RUN ln -s /app/butlerctl.py /usr/local/bin/butlerctl && chmod +x /app/*.py
ENV PYTHONUNBUFFERED=1 BUTLER_STATE_DIR=/data
EXPOSE 7070
HEALTHCHECK --interval=30s --timeout=5s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:7070/health')"
CMD ["python3", "/app/butlerd.py"]
