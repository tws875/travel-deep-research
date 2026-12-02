FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --create-home travel \
    && mkdir /data && chown travel /data
COPY app.py clarification.py nuitee.py ./
COPY web ./web
USER travel
ENV HOST=0.0.0.0 PORT=3000 TRAVEL_DB=/data/travel.sqlite3 PYTHONUNBUFFERED=1
EXPOSE 3000
CMD ["python", "app.py"]
