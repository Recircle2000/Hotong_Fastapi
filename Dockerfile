FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir --upgrade pip setuptools \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

ARG APP_VERSION=""
ARG BUILD_NUMBER=""
ARG GIT_SHA=""
ARG BUILT_AT=""

ENV APP_VERSION=${APP_VERSION} \
    BUILD_NUMBER=${BUILD_NUMBER} \
    GIT_SHA=${GIT_SHA} \
    BUILT_AT=${BUILT_AT}

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
