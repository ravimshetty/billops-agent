FROM python:3.13-slim
WORKDIR /app
RUN useradd --create-home app && mkdir -p /keys/private /keys/public && chown -R app /keys /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY billops billops
USER app
ENTRYPOINT ["python", "-m", "billops"]
