FROM python:3.12-slim

# Install ffmpeg and curl (ffmpeg for yt-dlp audio extraction, curl for deno install)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl unzip && \
    rm -rf /var/lib/apt/lists/*

# Install Deno (JS runtime required by yt-dlp for some YouTube formats)
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh && \
    deno --version

# Create a non-root user (UID 1000) to run the app
RUN useradd --uid 1000 --create-home appuser

WORKDIR /app

# Install Python dependencies as root so they land in the system site-packages
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY app/ ./app/

# Hand ownership to appuser
RUN chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
