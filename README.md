# BidWatch：Facebook 社團競標監控與提醒 Agent

BidWatch 會定時幫我看 Facebook 交易社團。看到新的競標貼文（hashtag 裡有「競標」，例如 #競標、#短期競標），就用開源 LLM 讀懂結標時間、直購價和防尾刀規則（時間寫法容易出錯的，會請 LLM 對照原文再檢查一次），再用 Telegram 通知我（附照片和連結）。我按「⭐ 關注」之後，它會把結標時間加進 Google 行事曆，在結標前 30 分鐘和 5 分鐘提醒我。

- Agent 類型：Model-Based Reflex Agent（固定流程 + 狀態 + Tool + LLM 理解）
- 三個 Tool：`fetch_group_posts`（抓貼文）、`send_notification`（Telegram 通知）、`create_calendar_event`（Google 行事曆）
- LLM：開源模型 Qwen3-4B-Instruct（`qwen3:4b-instruct`，Apache 2.0 授權），用 Ollama 在自己電腦執行，不用雲端 API 和金鑰
- 作業 3 加入「結標時間自我檢查」（Self-Reflection），改進前後的實驗在 `documents/作業3實驗結果.md`
- 除了 LLM server（Ollama）之外，整個系統用 Podman 容器執行

## 運作流程

```text
排程（晚上 7～12 點每 5 分鐘，其他時間每 15 分鐘）
  → fetch_group_posts：照發文時間排序打開社團，讀 FB 載入的貼文資料
  → SQLite：看過的貼文跳過
  → 有競標標籤（hashtag 裡有「競標」）的新貼文交給 LLM：是不是進行中的競標？結標時間？直購價？
  → 自我檢查（作業 3）：時間寫法容易出錯（明晚、週六、24:00、改期…）→ 請 LLM 對照原文和日曆再檢查一次結標時間
  → 規則檢查（Guardrails）：時間合不合理、是不是已經結標
  → send_notification：Telegram 通知（直購放第一行、附照片、⭐關注／略過按鈕）
使用者按「⭐ 關注」
  → 結標時間清楚 → create_calendar_event（結標前 30、5 分鐘提醒）
  → 結標時間不明確 → 請使用者回覆時間（例如 10/25 22:00）→ 加進行事曆
```

## 資料夾結構

```text
README.md            本說明
requirements.txt     Python 套件（容器用）
requirements-host.txt  在自己電腦登入 FB、授權 Google 用的套件
Containerfile        Podman 建置檔
.env.example         設定範例（複製成 .env）
src/bidwatch/
  __main__.py        指令入口（run / test / eval / login-fb / auth-google / telegram-id）
  agent.py           Agent 主流程
  fb_parser.py       解析 FB 載入的貼文資料
  llm_client.py      連到 Ollama（OpenAI 相容格式的 API）
  extractor.py       LLM 擷取（含提示詞、重試、快取）
  reflection.py      作業 3：結標時間自我檢查（Self-Reflection）
  guardrails.py      規則檢查
  store.py           SQLite 狀態資料庫
  scheduler.py       排程（尖峰時段）
  telegram_bot.py    接收 Telegram 按鈕和訊息
  timeparse.py       解析使用者輸入的時間
  trace.py           執行追蹤紀錄
  evaluate.py        測試集評估
  tools/             三個 Tool（各有正式版和測試版）
tests/               自動測試；tests/data/ 是去識別化的測試貼文和標準答案
documents/           作業說明、執行追蹤、測試結果、作業 3 實驗結果
```

## 系統需求

- Podman 4 以上（Windows、Mac 用 Podman Desktop）
- Ollama（跑開源模型用，見下面「準備開源模型」）；記憶體建議 8 GB 以上，模型檔約 2.5 GB
- 自己電腦上的 Python 3.10 以上：只有「第一次登入 FB」和「第一次授權 Google」要用，因為需要開瀏覽器（只要裝 `requirements-host.txt`）
- 帳號：Telegram、Google、有加入要監控社團的 Facebook 帳號（LLM 不需要帳號）

## 一、不用任何帳號先跑跑看

```bash
podman build -t bidwatch .
podman run --rm bidwatch python -m pytest -q
podman run --rm bidwatch python -m bidwatch test --fake-llm
podman run --rm bidwatch python -m bidwatch eval --cache tests/data/llm_cache.json
```

- `--fake-llm` 不會呼叫 LLM，而是直接用測試集的標準答案當作 LLM 的回應，只用來看整個流程。
- `eval --cache` 用專案裡存好的模型回應（`tests/data/llm_cache.json`，是用 qwen3:4b-instruct 跑出來的）重算正確率，沒有裝 Ollama 也能重現 `documents/測試結果.md` 的數字。

## 二、準備開源模型（Ollama）

**做法 A：在自己電腦裝 Ollama（Mac、Windows 建議用這個，可以用 GPU，比較快）**

1. 到 https://ollama.com/download 下載安裝，打開 Ollama。
2. 下載模型（約 2.5 GB）：

```bash
ollama pull qwen3:4b-instruct
```

容器裡用 `http://host.containers.internal:11434/v1` 連到自己電腦的 Ollama（`.env.example` 已經寫好）。確認連得到：

```bash
podman run --rm bidwatch python -m bidwatch check-llm
```

**做法 B：Ollama 也用 Podman 跑（Linux 或不想裝 Ollama 時）**

把 Ollama 和 BidWatch 放在同一個 pod，BidWatch 用 `localhost` 就連得到（只用 CPU，會慢一點）：

```bash
podman pod create --name bidwatch-pod
podman run -d --pod bidwatch-pod --name ollama -v ollama:/root/.ollama docker.io/ollama/ollama:0.40.19
podman exec ollama ollama pull qwen3:4b-instruct
podman run --rm --pod bidwatch-pod -e LLM_BASE_URL=http://localhost:11434/v1 bidwatch python -m bidwatch check-llm
```

之後的 `podman run` 指令都加上 `--pod bidwatch-pod -e LLM_BASE_URL=http://localhost:11434/v1` 就好。

## 三、設定

先把設定範例複製一份，並建立放資料的 `state` 資料夾：

```bash
cp .env.example .env
mkdir -p state
```

| 環境變數 | 說明 |
| --- | --- |
| `LLM_BASE_URL` | Ollama 的位址；在容器裡用 `http://host.containers.internal:11434/v1`（預設），直接在電腦上跑用 `http://localhost:11434/v1` |
| `LLM_MODEL` | 預設 `qwen3:4b-instruct` |
| `REFLECTION` | 結標時間自我檢查：`off` 不檢查、`risky` 時間寫法容易出錯才檢查（預設）、`always` 每篇都檢查 |
| `TELEGRAM_BOT_TOKEN` | 在 Telegram 找 @BotFather，輸入 `/newbot` 建立機器人後拿到 |
| `TELEGRAM_CHAT_ID` | 自己的聊天室 ID，查法見下面 |
| `FB_GROUP_IDS` | 社團網址 `facebook.com/groups/` 後面的數字，多個用逗號分隔 |
| `GOOGLE_CALENDAR_ID` | 預設 `primary`（自己的主要行事曆） |
| `REMINDER_MINUTES` | 結標前幾分鐘提醒，預設 `30,5` |
| `PEAK_HOURS`、`PEAK_INTERVAL_MIN`、`NORMAL_INTERVAL_MIN` | 尖峰時段和檢查間隔，預設晚上 19～23 點每 5 分鐘、其他時間每 15 分鐘 |
| `MAX_SCROLLS` | 每次最多往下捲幾次，預設 6 |
| `FIRST_RUN_HOURS` | 第一次執行只處理最近幾小時的貼文，預設 6 |

**查 Telegram chat id**：先在 Telegram 對自己的機器人傳 `/start`，再執行：

```bash
podman run --rm --env-file .env bidwatch python -m bidwatch telegram-id
```

**第一次登入 FB 和授權 Google**（在自己電腦執行，會開瀏覽器）：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-host.txt
playwright install chromium

PYTHONPATH=src python -m bidwatch login-fb
PYTHONPATH=src python -m bidwatch auth-google
```

Windows PowerShell 的寫法：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-host.txt
playwright install chromium
$env:PYTHONPATH = "src"
python -m bidwatch login-fb
python -m bidwatch auth-google
```

- `login-fb`：在打開的瀏覽器登入 Facebook，登入成功後會自動存檔並關閉視窗，存成 `state/fb_state.json`（也會記下瀏覽器的 User-Agent，之後抓貼文時用一樣的）。程式不會存密碼。
- `auth-google`：要先到 Google Cloud Console 建立專案，啟用 Google Calendar API，設定 OAuth 同意畫面，再建立「電腦版應用程式」的 OAuth 用戶端，下載 JSON 存成 `state/google_client_secret.json`。OAuth 同意畫面要按「發布應用程式」改成正式版，不然授權 7 天就會失效。

## 四、執行

**測試模式（使用真的 LLM，要先開 Ollama）**：讀 `tests/data/test_posts.json`，通知和行事曆印在畫面上，並把執行追蹤存成 Markdown（會出現在自己電腦的 `state/` 資料夾）。

```bash
podman run --rm --env-file .env -v "$PWD/state:/app/state" bidwatch \
  python -m bidwatch test --trace-md state/執行追蹤.md
```

**正式模式**：

```bash
podman run -d --name bidwatch --restart=unless-stopped \
  --env-file .env -v "$PWD/state:/app/state" bidwatch
podman logs -f bidwatch     # 看執行紀錄
podman stop bidwatch        # 停止
```

Windows PowerShell 請把 `"$PWD/state:/app/state"` 換成 `"${PWD}/state:/app/state"`。

在 Telegram 可以用的指令：`/status` 看目前狀態；收到「結標時間不明確」的通知時，按「⭐ 關注」之後直接回覆時間，例如 `10/25 22:00`。

## 五、測試

```bash
podman run --rm bidwatch python -m pytest -q
podman run --rm --env-file .env -v "$PWD/state:/app/state" bidwatch \
  python -m bidwatch eval --out state/測試結果.md
```

- `pytest`：65 個自動測試，不需要任何帳號，也不用裝 Ollama（LLM 用假的代替），包含解析 FB 資料、規則檢查、Agent 流程和各種失敗情境；其中 5 個會用容器裡的瀏覽器打開本機的假社團網頁，測試抓貼文的 Tool。
- `eval`：用 30 篇測試貼文和標準答案，計算 LLM 判斷的正確率，輸出成「Test ID／預期／實際／Pass、Fail」表格。加 `--fresh` 會不管快取、每篇重新問模型；加 `--reflection off` 可以看沒有自我檢查時的結果。
- 模型的回應和花的時間會存在 `state/llm_cache.json`，同一篇不用重問。把跑出來的結果放進專案，助教沒有裝模型也能重跑：

```bash
cp state/執行追蹤.md state/測試結果.md documents/
cp state/llm_cache.json tests/data/llm_cache.json
podman build -t bidwatch .
podman run --rm bidwatch python -m bidwatch eval --cache tests/data/llm_cache.json
```

**作業 3 實驗（改進前後比較）**：同一份 30 篇測試資料，比較自我檢查 `off`（改進前，也就是作業 2）、`risky`（改進後）、`always`（每篇都檢查）三種設定的正確率、LLM 呼叫次數和時間：

```bash
# 用真的模型重新跑（要先開 Ollama）
podman run --rm --env-file .env -v "$PWD/state:/app/state" bidwatch \
  python -m bidwatch eval --compare --fresh --cache state/hw3_llm_cache.json --out state/作業3實驗結果.md

# 不用模型，用專案裡存好的回應重算（數字會和 documents/作業3實驗結果.md 一樣）
podman run --rm bidwatch python -m bidwatch eval --compare --cache tests/data/llm_cache.json
```

快取裡也記下了每次呼叫花的時間，所以用快取重算時，時間也會和當初實際跑的一樣。

## 六、預期輸出

測試模式的通知長這樣：

```text
  ┌─ Telegram 通知（測試模式）
  │ ⚡ 有直購：$150
  │ 🔔 新競標：偶活 PR 卡
  │ ⏰ 結標：10/22（四）23:00
  │ 起標 50・每標 10
  │ https://www.facebook.com/groups/100000000000001/posts/9000000000000014/
  │ [附 1 張照片] [⭐ 關注] [略過]
  └─────────────
```

執行追蹤長這樣（節錄；完整的在 `documents/執行追蹤.md`）：

```text
[輸入] 排程觸發：檢查 1 個社團
[工具呼叫] fetch_group_posts(group_id=100000000000001, 已看過 0 篇)
[觀察] 抓到 30 篇貼文
[決策] 新貼文 30 篇，其中有競標標籤的 27 篇 → 交給 LLM 判斷
[工具呼叫] llm_extract(post=9000000000000011)
[觀察] LLM 判斷：是競標、進行中、結標 2026-10-21 20:00
[決策] 用了相對日期、時間用中文數字 → 請 LLM 對照原文再檢查一次結標時間
[工具呼叫] llm_reflect(post=9000000000000011)
[觀察] 自我檢查（…「明晚」指第二天晚上，即10月21日晚上；「十點」為22:00…） → 結標時間 2026-10-21 20:00 改成 2026-10-21 22:00
[決策] 規則檢查通過 → 通知使用者
[工具呼叫] send_notification(post=9000000000000011, 照片 3 張)
……
[工具呼叫] llm_extract(post=9000000000000014)
[觀察] LLM 判斷：是競標、進行中、結標 2026-10-22 23:00、直購 150
[決策] 時間寫法單純 → 不用再檢查
[決策] 規則檢查通過 → 通知使用者
[工具呼叫] send_notification(post=9000000000000014, 照片 1 張)
[輸入] 使用者按了「關注」（post=9000000000000014）
[工具呼叫] create_calendar_event(title=結標：偶活 PR 卡, time=10/22（四）23:00)
[結果] 已加入行事曆（結標前 30、5 分鐘提醒）
```

第二次檢查時，同樣的貼文會顯示「沒有新貼文」，不會重複通知。

## 七、除錯

| 狀況 | 處理方式 |
| --- | --- |
| Telegram 收到「FB 登入失效」 | 在自己電腦照上面的步驟重新執行 `login-fb`，存好之後程式會自動恢復檢查 |
| Telegram 收到「連續 3 次抓不到貼文」 | 可能是網路、FB 改版或帳號被要求驗證；用 `podman logs bidwatch` 看錯誤訊息 |
| 一直抓不到貼文 | 程式會把當時的畫面截圖存在 `state/logs/debug/`，打開看看 FB 顯示了什麼；也可以在自己的瀏覽器確認帳號還能正常進社團。FB 改版時要修改 `fb_parser.py` |
| Telegram 沒收到通知 | 確認有先對機器人傳 `/start`，以及 `TELEGRAM_CHAT_ID` 正確 |
| 行事曆加入失敗 | 程式會改用 Telegram 在結標前提醒；重新執行 `auth-google`，並確認 OAuth 同意畫面已經發布 |
| Linux 掛載 `state` 出現權限錯誤 | 把 `-v "$PWD/state:/app/state"` 改成 `-v "$PWD/state:/app/state:Z"` |
| 出現「連不到 LLM server」 | 確認 Ollama 有打開（Mac 右上角有羊駝圖示），再執行 `check-llm`；Linux 可以改用上面的做法 B |
| 出現「還沒有模型 qwen3:4b-instruct」 | 執行 `ollama pull qwen3:4b-instruct` |
| 測試模式說需要 Ollama | 先開 Ollama，或加 `--fake-llm` 只看流程 |

## 隱私與安全

- `.env`（金鑰）和 `state/`（登入狀態、資料庫）都在 `.gitignore` 裡，不會上傳 GitHub。
- 對 Facebook 只讀不寫，不會自動留言或出價；每次檢查時間會隨機晚 0～60 秒。
- 貼文內文和照片網址超過 7 天會自動刪掉，資料庫只留貼文 ID 和時間用來去重；結束超過 7 天的競標紀錄也會刪掉。執行紀錄（`state/logs`）和 LLM 快取裡會有商品名稱，不需要時可以直接刪掉。
- `tests/data` 的測試貼文是仿照真實格式改寫的，已經去掉名字、聯絡方式和真實連結。
