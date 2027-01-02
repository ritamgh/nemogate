# Results page for Nebius Serverless Endpoints. Build from the repo root (see report/README.md):
#   docker build --platform linux/amd64 -f report/Dockerfile -t <image> .
# The root .dockerignore is an allow-list shared with ./Dockerfile, so .env never enters the
# context; only serve.py and results/site/ are copied into this image.
FROM python:3.12-slim

RUN useradd --system --no-create-home --uid 10001 page
WORKDIR /app
COPY report/__init__.py report/serve.py report/
COPY results/site/ site/

USER 10001
ENV PORT=8080
EXPOSE 8080
CMD ["python", "-m", "report.serve", "--dir", "site"]
