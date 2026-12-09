# AuraSphere NAS Fast Indexer

**Official Open-Source Companion Indexer for [AuraSphere](https://oscar120601.github.io/aurasphere-nas-indexer/)** — the Pure-LAN Spatial Video & Photo Player for Meta Quest 3 / 3S.

[繁體中文部署教學 (Traditional Chinese)](./README_zh-TW.md) · [Privacy Policy](./docs/privacy.html)

---

## Why Use the Companion NAS Indexer?

AuraSphere works completely standalone over SMB 2/3 — no server required.
However, if you have a **large NAS library (10,000 – 250,000+ photos & videos)**, running this lightweight Docker container directly on your NAS unlocks instant performance:

- **Blazing-Fast Local Disk Indexing**: Scans 200,000+ files directly on NAS storage in minutes (incremental daily checks take **~20–30 seconds**).
- **Zero-Touch Daily Auto-Schedules**: Schedule daily checks (e.g., 03:00 AM). If nothing changed, nothing is rewritten. When new photos/videos arrive, a tiny **micro-delta file** is generated so your headset silently syncs in **< 1 second** on launch.
- **Synology Photos `@eaDir` Native Support**: Reuses Synology's pre-rendered `SYNOPHOTO_THUMB_M.jpg` thumbnails automatically so you never waste gigabytes duplicating thumbnails.
- **EXIF Dates & GPS World Map Ready**: Extracts capture timestamps and GPS coordinates directly on the NAS so AuraSphere's **World Photo Map**, **Year/Month filters**, and **On This Day** work out of the box.
- **Optional AES-256-GCM Encrypted Private Space**: Keeps isolated Private Space indexes encrypted end-to-end with your 4-digit PIN right on your own NAS.
- **100% Local LAN & Open Source**: Inspect every line of Python code. Zero telemetry, zero cloud uploads.

---

## Quick Start with Docker Compose (Synology / QNAP / TrueNAS / Unraid / Linux)

### 1. Clone or Download this Repository onto Your NAS

```bash
git clone https://github.com/oscar120601/aurasphere-nas-indexer.git
cd aurasphere-nas-indexer
```

### 2. Edit `docker-compose.yml`

Set `NAS_HOST_IP` to the **exact LAN IP address** you enter in AuraSphere on your Meta Quest, and map your NAS shared folders to `/nas/<EXACT_SMB_SHARE_NAME>`:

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
      - TZ=America/Los_Angeles
    volumes:
      - ./data:/nas/aurasphere-sync
      - /volume1/homes/YOUR_USERNAME:/nas/home
      - /volume1/Media:/nas/Media
```

> **Tip**: On Synology DSM 7 Container Manager, create a new Project pointing to this folder and click **Build & Start**.

### 3. Launch & Open the Web Dashboard

```bash
docker compose up -d --build
```

Open your browser to:

```text
http://<YOUR_NAS_IP>:8765
```

1. Switch to **Setup / Edit Task** (`⚙️`).
2. Select your mounted NAS share and add your Video and/or Photo folders.
3. Choose your Backup Location (e.g., `aurasphere-sync/backup_main`).
4. Click **Save Schedule** (e.g., daily at `03:00`) and run your first index!

### 4. Restore in AuraSphere on Meta Quest

1. Open **AuraSphere** → **Library** → **Indexing & Sync Mode** → select **NAS Docker Sync Mode**.
2. Tap **Choose Folder** and select the exact same backup location on your NAS.
3. Tap **Restore & Merge from NAS** — done! Future updates sync silently on launch.

---

## Running Tests

```bash
python3 -m unittest test_indexer_compat.py -v
```

## License

This companion indexer is released under the [MIT License](./LICENSE).
