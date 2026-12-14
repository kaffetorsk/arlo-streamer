# jrottenberg/ffmpeg:4.3-ubuntu (Ubuntu 20.04) is EOL, and deadsnakes no longer
# ships python3.11 for it. Use the official Python image with Debian's ffmpeg.
FROM python:3.11-slim

RUN apt-get update \
    && apt-get -y install --no-install-recommends ffmpeg git \
    && rm -rf /var/lib/apt/lists/*

# Same working directory as the old base image (idle videos are written here)
WORKDIR /tmp/workdir

# Unbuffered logging
ENV PYTHONUNBUFFERED=TRUE

COPY idle.mp4 eye.png requirements.txt ./

RUN pip install --no-cache-dir -U --upgrade-strategy eager -r requirements.txt

COPY *.py ./

ENTRYPOINT ["python", "main.py"]
