FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY bdg_predictor ./bdg_predictor
# Run as a non-root user; the app only needs write access to /app
# (logs / model checkpoint), which we hand over explicitly.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/logs /app/bdg_predictor/logs /app/models \
    && chown -R appuser:appuser /app
USER appuser
# Platforms inject $PORT; the server binds 0.0.0.0:$PORT when PORT is set.
EXPOSE 8787
# No curl in slim images: probe /health with the stdlib. The port
# follows $PORT when the platform injects one, else the local default.
# PORT="" (or whitespace) counts as unset, matching resolve_bind();
# a plain get-with-default would build http://127.0.0.1:/health.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port = (os.environ.get('PORT') or '').strip() or '8787'; urllib.request.urlopen('http://127.0.0.1:' + port + '/health', timeout=4)"
CMD ["python", "bdg_predictor/model_api_server.py"]
