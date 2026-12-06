FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/qa
COPY requirements-dev.lock .
RUN pip install --no-cache-dir -r requirements-dev.lock && useradd --create-home qa
COPY app app
COPY migrations migrations
COPY alembic.ini .
USER qa
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
