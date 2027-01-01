FROM python:3.12-alpine

# Build a second version for instance refresh demos with:
#   docker build --build-arg APP_VERSION=v2 -t asg-sim/test-app:v2 testapp/
ARG APP_VERSION=v1
ENV APP_VERSION=${APP_VERSION} \
    PORT=8080 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY app.py .
EXPOSE 8080
CMD ["python", "app.py"]
