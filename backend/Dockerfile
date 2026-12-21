# Stage 1: Build Python dependencies into an isolated virtual environment
FROM public.ecr.aws/docker/library/python:3.12-slim AS builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Stage 2: Hardened non-root runtime image (no compiler toolchain)
FROM public.ecr.aws/docker/library/python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 iputils-ping traceroute mtr-tiny nmap postgresql-client git libcap2-bin \
    && rm -rf /var/lib/apt/lists/* \
    # Grant raw-socket capabilities directly via file caps so non-root `netguard`
    # user works when `worker` / `discovery` services add NET_RAW/NET_ADMIN.
    && setcap cap_net_raw,cap_net_admin+eip "$(readlink -f $(command -v nmap))" \
    && setcap cap_net_raw+eip "$(readlink -f $(command -v ping))" \
    && setcap cap_net_raw+eip "$(readlink -f $(command -v traceroute))" \
    && setcap cap_net_raw+eip "$(readlink -f $(command -v mtr))"

COPY --from=builder /opt/venv /opt/venv
COPY . .
RUN chmod +x entrypoint.sh

RUN groupadd -r netguard && useradd -r -g netguard -d /app -s /usr/sbin/nologin netguard \
    && mkdir -p /app/data/backups /app/data/terminal-recordings /app/data/captures /app/data/archives \
    && chown -R netguard:netguard /app

USER netguard

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]