# BidWatch 容器（用 Podman 建置）
# 基底是 Playwright 官方的 Python 映像檔，裡面已經裝好對應版本的 Chromium。
FROM mcr.microsoft.com/playwright/python:v1.64.1-jammy

# tini：幫忙收掉瀏覽器關閉後留下的子行程，也讓 podman stop 可以馬上停止
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

# LLM_BASE_URL：容器裡連到自己電腦上的 Ollama（Podman 會把 host.containers.internal 指到本機）
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    TZ=Asia/Taipei \
    STATE_DIR=/app/state \
    LLM_BASE_URL=http://host.containers.internal:11434/v1 \
    LLM_MODEL=qwen3:4b-instruct

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pytest.ini .
COPY src/ src/
COPY tests/ tests/

# 資料庫、FB 登入狀態、Google 授權都放在 /app/state，用 volume 保存
VOLUME ["/app/state"]

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "bidwatch", "run"]
