# The cloud service image.
#
# Build context is `cloud/`, and the tree is copied to /app/cloud with WORKDIR
# /app -- because the service is imported as `cloud.app`, not as `app`. Getting
# that wrong produces a container that starts, serves, and imports a *different*
# `cloud` package than the tests did.
#
#   docker build -t veyviz-cloud ./cloud
#   docker run --rm -e VEYVIZ_PG_HOST=db veyviz-cloud
#
# There is no secret in this file and none baked into the image. The signing key,
# the database URL and the notification gateway all arrive as environment at run
# time; see docs/phase-4-review.md for the list and for what a real deployment
# has to provide that a compose file cannot.

FROM python:3.11-slim AS runtime

# PYTHONDONTWRITEBYTECODE keeps the image and the read-only filesystem happy;
# PYTHONUNBUFFERED means a crash loop's last log line is actually in the log.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies before source, so an edit to a handler does not re-resolve the
# whole dependency tree. psycopg[binary] ships its own libpq, which is why there
# is no apt-get here at all.
COPY requirements.txt /app/cloud/requirements.txt
RUN pip install --no-cache-dir -r /app/cloud/requirements.txt

COPY . /app/cloud/

# Not root. The service opens one port, reads its configuration from the
# environment and writes nothing to disk; there is nothing it needs uid 0 for,
# and "we will tighten it later" is how a container ends up running as root in
# production for three years.
RUN useradd --system --uid 10001 --no-create-home veyviz \
    && chown -R veyviz:veyviz /app
USER veyviz

EXPOSE 8080

# The probe the container runtime uses is the same one the load balancer uses,
# and it is the *liveness* one: /readyz would restart every replica when the
# database hiccupped, turning a recoverable blip into a stampede.
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"

# Module form rather than a bare `uvicorn`, so the process reads VEYVIZ_BIND,
# VEYVIZ_PORT and the proxy-header settings from one place that is under test.
CMD ["python3", "-m", "cloud.app"]
