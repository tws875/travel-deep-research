FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=secret,id=proxy_ca \
    if [ -f /run/secrets/proxy_ca ]; then export PIP_CERT=/run/secrets/proxy_ca; fi; \
    pip install --no-cache-dir -r requirements.txt \
    && useradd --system --create-home travel \
    && mkdir /data && chown travel /data
COPY --chown=travel:travel app.py clarification.py nuitee.py ./
COPY --chown=travel:travel web ./web
USER travel
ENV HOST=0.0.0.0 PORT=3000 TRAVEL_DB=/data/travel.sqlite3 PYTHONUNBUFFERED=1
EXPOSE 3000
CMD ["python", "app.py"]
