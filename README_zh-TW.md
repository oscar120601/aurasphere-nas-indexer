# AuraSphere NAS 高速建庫引擎 (Docker 伴侶工具)

**[AuraSphere](https://oscar120601.github.io/aurasphere-nas-indexer/) 官方開源 NAS 加速建庫工具** — 專為 Meta Quest 3 / 3S 打造的純區網空間劇院與相片牆伴侶。

[English Guide](./README.md) · [隱私權政策 (Privacy Policy)](./docs/privacy.html)

---

## 為什麼推薦搭配 NAS Docker 加速引擎？

AuraSphere 本身就能直接透過 SMB 2/3 獨立連線使用；但若你的 NAS 收藏了 **數萬～二十萬張以上的相片與高畫質影片**，直接在 NAS 上跑這個輕量 Docker 容器能讓體驗直接起飛：

- **極速本機硬碟建庫**：直接在 NAS 本機多執行緒掃描（20 萬筆增量檢查僅需約 **20～30 秒**）。
- **全自動每日排程 ＋ 微型差分秒收**：每天定時檢查新增／刪除異動；無異動則不改寫檔案，有異動會產生極小差分檔，讓頭盔開機 **1 秒內靜默自動同步**！
- **原生支援 Synology Photos `@eaDir` 縮圖**：直接共用群暉現成縮圖，免額外佔用數 GB 硬碟空間。
- **本機擷取 EXIF 拍攝日期與 GPS 定位**：直接為 AuraSphere 的 **旅遊世界地圖**、**年份／月份篩選** 與 **那年今天** 準備好完整資料。
- **支援個人空間 AES-256-GCM 端到端加密同步**：個人空間索引於 NAS 本機以你的 4 位數存取碼加密保存。
- **100% 純區網開源透明**：全開源 Python 程式碼可供檢視，零雲端上傳、零追蹤。

---

## Synology / QNAP / Docker 快速部署

### 1. 下載此工具資料夾至 NAS（例如 `/volume1/docker/aurasphere-indexer`）

### 2. 編輯 `docker-compose.yml`

- 將 `NAS_HOST_IP` 改為你在 AuraSphere 連線時填寫的 **NAS 區網 IP**（例如 `192.168.1.100`）。
- 將右側的 `/nas/<共享名稱>` 對應到與你 SMB 共享名稱**完全一致**的名稱：

```yaml
services:
  aurasphere-indexer:
    build: .
    container_name: aurasphere-indexer
    restart: unless-stopped
    ports:
      - "8765:8765"
    environment:
      - NAS_HOST_IP=192.168.1.100
      - DOCKER_NAS_ROOT=/nas
      - TZ=Asia/Taipei
    volumes:
      - ./data:/nas/aurasphere-sync
      - /volume1/homes/你的帳號:/nas/home
      - /volume1/Media:/nas/Media
```

### 3. 啟動容器並開啟網頁控制台

```bash
docker compose up -d --build
```

（Synology 使用者亦可直接打開 **Container Manager → 專案 → 新增** 選擇此資料夾一鍵啟動！）

打開瀏覽器前往：`http://<你的NAS_IP>:8765`
1. 切到 **「⚙️ 建立 / 編輯任務」**，勾選要建立索引的影片庫／相片庫資料夾。
2. 選擇備份存放位置並點擊 **「儲存排程」**（例如每天 `03:00`），接著按 **「立即執行」**。
3. 回到頭盔上的 **AuraSphere → 資料庫 → 選擇相同備份位置 → 從 NAS 合併還原**，從此每日自動更新！

## 授權條款

本伴侶建庫工具採用 [MIT License](./LICENSE) 開源授權。
