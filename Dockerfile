FROM python:3.12.2-slim

ENV context ''
ENV port 8000 
WORKDIR /code

# Install system dependencies for OCR (tesseract and poppler)
RUN apt-get update && apt-get install -y \
    tesseract-ocr \
    poppler-utils \
    && rm -rf /var/lib/apt/lists/*

COPY . /code

RUN pip install --no-cache-dir --upgrade -r /code/requirements.txt

# Start the NexClaim FastAPI backend using the port environment variable
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${port}"]
