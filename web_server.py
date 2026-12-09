#!/usr/bin/env python3
"""
QuestInfuseVR Mac High-Speed Companion Indexer — Local Web UI Server

Starts a local-only HTTP server on 127.0.0.1 and opens a modern dark glassmorphism dashboard
in the user's default macOS browser. Zero third-party Python web frameworks required.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure sibling import works regardless of CWD
sys.path.insert(0, str(Path(__file__).resolve().parent))

from indexer_engine import (  # noqa: E402
    FolderTarget,
    IndexJobConfig,
    MacLibraryIndexer,
    detect_system_tools,
    discover_smb_mounts,
    list_subdirectories,
    load_existing_backup,
)

INDEXER = MacLibraryIndexer()


def _resolve_schedule_store_path() -> Path:
    explicit = os.environ.get("SCHEDULE_CONFIG_PATH", "").strip()
    if explicit:
        return Path(explicit)
    docker_app_dir = Path("/nas/docker/questinfuse-indexer")
    if docker_app_dir.is_dir():
        return docker_app_dir / "schedule_config.json"
    docker_backups = Path("/backups")
    if docker_backups.is_dir():
        return docker_backups / "schedule_config.json"
    return Path.home() / ".questinfuse_indexer_schedule.json"


def _build_job_config_from_dict(body: dict[str, Any]) -> IndexJobConfig:
    sync_root = str(body.get("syncRootMount") or "").strip()
    sync_sub = str(body.get("syncSubPath") or "").strip()
    profile = str(body.get("profile") or "standard").strip().lower()
    pin = body.get("pin")
    workers = int(body.get("workers") or 16)
    force_rebuild = bool(body.get("forceRebuildThumbs", False))
    index_only = bool(body.get("indexOnly", False))
    skip_exif_gps = bool(body.get("skipExifGps", False))
    skip_ffprobe_when_poster_exists = bool(body.get("skipFfprobeWhenPosterExists", True))
    use_gzip = bool(body.get("useGzip", True))
    raw_targets = body.get("targets") or []
    targets = [
        FolderTarget(
            mount_path=str(t.get("mountPath") or "").strip(),
            host=str(t.get("host") or "").strip(),
            share_name=str(t.get("shareName") or "").strip(),
            sub_path=str(t.get("subPath") or "").strip(),
            content_type=str(t.get("contentType") or "VIDEO").strip().upper(),
            label=str(t.get("label") or "").strip(),
        )
        for t in raw_targets
    ]
    return IndexJobConfig(
        sync_root_mount=sync_root,
        profile=profile,
        targets=targets,
        sync_sub_path=sync_sub,
        pin=str(pin) if pin is not None and str(pin).strip() else None,
        workers=workers,
        force_rebuild_thumbs=force_rebuild,
        index_only=index_only,
        skip_exif_gps=skip_exif_gps,
        skip_ffprobe_when_poster_exists=skip_ffprobe_when_poster_exists,
        use_gzip=use_gzip,
    )


class DailyScheduleManager:
    """
    Lightweight persistent daily scheduler for Synology Docker / Mac Companion Indexer.
    Runs each enabled job once per day at its configured local HH:MM time (e.g. 03:00),
    persisting configuration & last-run results to `schedule_config.json`.
    """

    def __init__(self, indexer: MacLibraryIndexer, store_path: Optional[Path] = None) -> None:
        self._indexer = indexer
        self._store_path = store_path or _resolve_schedule_store_path()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._jobs: list[dict[str, Any]] = []
        self._load()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="DailyScheduleLoop")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _load(self) -> None:
        try:
            if self._store_path.is_file():
                raw = json.loads(self._store_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self._jobs = raw
        except Exception:
            self._jobs = []

    def _save_locked(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._store_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._jobs, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._store_path)
        except Exception as exc:
            print(f"[DailyScheduleManager] 儲存排程檔失敗：{exc}")

    def list_public_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for j in self._jobs:
                copy_j = {k: v for k, v in j.items() if k != "jobConfig"}
                cfg = j.get("jobConfig") or {}
                targets = cfg.get("targets") or []
                copy_j["profile"] = cfg.get("profile", "standard")
                copy_j["syncRootMount"] = cfg.get("syncRootMount", "")
                copy_j["syncSubPath"] = cfg.get("syncSubPath", "")
                copy_j["targetCount"] = len(targets)
                copy_j["targets"] = targets
                copy_j["workers"] = int(cfg.get("workers") or 16)
                copy_j["indexOnly"] = bool(cfg.get("indexOnly", False))
                copy_j["skipExifGps"] = bool(cfg.get("skipExifGps", False))
                copy_j["skipFfprobeWhenPosterExists"] = bool(cfg.get("skipFfprobeWhenPosterExists", True))
                copy_j["useGzip"] = bool(cfg.get("useGzip", True))
                copy_j["hasPin"] = bool(cfg.get("pin"))
                out.append(copy_j)
            return out

    def upsert_job(self, name: str, run_time: str, enabled: bool, job_config_dict: dict[str, Any], job_id: Optional[str] = None) -> dict[str, Any]:
        norm_time = run_time.strip()
        if not re.match(r"^\d{2}:\d{2}$", norm_time):
            raise ValueError("時間格式必須為 HH:MM（例如 03:00）")
        hh, mm = int(norm_time[:2]), int(norm_time[3:])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("時間範圍無效（00:00 ~ 23:59）")
        # Validate config early
        cfg = _build_job_config_from_dict(job_config_dict)
        if not cfg.targets:
            raise ValueError("請先選擇至少一個要排程掃描的資料夾。")
        if cfg.profile == "private" and (not cfg.pin or len(cfg.pin.strip()) < 4):
            raise ValueError("加密空間排程需要 4 位數存取碼。")

        with self._lock:
            existing = None
            if job_id:
                existing = next((x for x in self._jobs if x.get("id") == job_id), None)
            if existing is None:
                # Match same profile + syncSubPath so re-saving updates in place cleanly
                existing = next(
                    (
                        x for x in self._jobs
                        if (x.get("jobConfig") or {}).get("profile") == cfg.profile
                        and str((x.get("jobConfig") or {}).get("syncSubPath") or "").strip("/") == cfg.sync_sub_path.strip("/")
                    ),
                    None,
                )
            if existing is not None:
                existing["name"] = name.strip() or existing.get("name") or "每日自動增量建庫"
                existing["runTime"] = norm_time
                existing["enabled"] = bool(enabled)
                existing["jobConfig"] = job_config_dict
                entry = existing
            else:
                entry = {
                    "id": job_id or uuid.uuid4().hex[:10],
                    "name": name.strip() or ("主空間每日同步" if cfg.profile == "standard" else "加密空間每日同步"),
                    "runTime": norm_time,
                    "enabled": bool(enabled),
                    "lastRunDate": "",
                    "lastRunAt": "",
                    "lastRunStatus": "never",
                    "lastRunSummary": "尚未自動執行",
                    "jobConfig": job_config_dict,
                }
                self._jobs.append(entry)
            self._save_locked()
        return self.list_public_jobs()[-1]

    def set_enabled(self, job_id: str, enabled: bool) -> bool:
        with self._lock:
            for j in self._jobs:
                if j.get("id") == job_id:
                    j["enabled"] = bool(enabled)
                    self._save_locked()
                    return True
        return False

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            before = len(self._jobs)
            self._jobs = [j for j in self._jobs if j.get("id") != job_id]
            if len(self._jobs) != before:
                self._save_locked()
                return True
        return False

    def run_job_async(self, job_id: str) -> bool:
        with self._lock:
            job = next((dict(j) for j in self._jobs if j.get("id") == job_id), None)
        if not job or self._indexer.is_running():
            return False
        t = threading.Thread(target=self._execute_scheduled_job, args=(job, False), daemon=True)
        t.start()
        return True

    def check_due_jobs_once(self, now: Optional[datetime.datetime] = None) -> list[str]:
        now = now or datetime.datetime.now()
        today = now.strftime("%Y-%m-%d")
        now_hhmm = now.strftime("%H:%M")
        due: list[dict[str, Any]] = []
        with self._lock:
            for j in self._jobs:
                if not j.get("enabled"):
                    continue
                run_time = str(j.get("runTime") or "03:00")
                if j.get("lastRunDate") == today:
                    continue
                if now_hhmm >= run_time:
                    due.append(dict(j))
        ran_ids: list[str] = []
        for job in due:
            if self._stop_event.is_set() or self._indexer.is_running():
                break
            self._execute_scheduled_job(job, mark_today=True, run_dt=now)
            ran_ids.append(str(job.get("id")))
        return ran_ids

    def _execute_scheduled_job(
        self,
        job: dict[str, Any],
        mark_today: bool = True,
        run_dt: Optional[datetime.datetime] = None,
    ) -> None:
        now = run_dt or datetime.datetime.now()
        job_id = str(job.get("id"))
        try:
            cfg = _build_job_config_from_dict(job.get("jobConfig") or {})
            # Never force-rebuild all thumbnails on unattended daily runs!
            cfg.force_rebuild_thumbs = False
            result = self._indexer.run_blocking(cfg)
            status = str(result.get("state") or "completed")
            summary = str(result.get("message") or "執行完成")
        except Exception as exc:
            status = "error"
            summary = f"排程失敗：{exc}"

        with self._lock:
            for j in self._jobs:
                if j.get("id") == job_id:
                    if mark_today:
                        j["lastRunDate"] = now.strftime("%Y-%m-%d")
                    j["lastRunAt"] = now.strftime("%Y-%m-%d %H:%M")
                    j["lastRunStatus"] = status
                    j["lastRunSummary"] = summary
                    break
            self._save_locked()

    def _loop(self) -> None:
        while not self._stop_event.wait(20.0):
            try:
                self.check_due_jobs_once()
            except Exception as exc:
                print(f"[DailyScheduleManager] 排程檢查例外：{exc}")


SCHEDULER = DailyScheduleManager(INDEXER)

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>QuestInfuseVR · Mac 高速建庫幫手</title>
<style>
  :root {
    --bg: #080d17;
    --card: rgba(18, 27, 45, 0.78);
    --card-border: rgba(148, 179, 255, 0.16);
    --text: #eef4ff;
    --muted: #8fa2c2;
    --accent: #38bdf8;
    --accent-2: #818cf8;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #f87171;
    --purple: #c084fc;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang TC", "Noto Sans TC", sans-serif;
    background: radial-gradient(circle at 12% 8%, #152544 0%, var(--bg) 52%, #050811 100%);
    color: var(--text);
    min-height: 100vh;
    padding: 24px 20px 60px;
  }
  .container { max-width: 1080px; margin: 0 auto; }
  .header {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    margin-bottom: 20px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 14px; }
  .logo {
    width: 44px; height: 44px; border-radius: 14px;
    background: linear-gradient(135deg, #38bdf8, #a855f7, #fb923c);
    display: grid; place-items: center; font-weight: 800; font-size: 20px; color: #050b16;
    box-shadow: 0 8px 24px rgba(56, 189, 248, 0.28);
  }
  h1 { margin: 0; font-size: 22px; letter-spacing: 0.3px; }
  .subtitle { color: var(--muted); font-size: 13px; margin-top: 2px; }
  .tool-pills { display: flex; gap: 8px; flex-wrap: wrap; }
  .pill {
    font-size: 12px; padding: 5px 10px; border-radius: 999px;
    background: rgba(255,255,255,0.06); border: 1px solid var(--card-border);
    color: var(--muted);
  }
  .pill.ok { color: #a7f3d0; border-color: rgba(52,211,153,0.35); background: rgba(52,211,153,0.1); }
  .pill.warn { color: #fde68a; border-color: rgba(251,191,36,0.35); background: rgba(251,191,36,0.1); }

  .grid { display: grid; grid-template-columns: 1.05fr 0.95fr; gap: 18px; }
  @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }

  .card {
    background: var(--card);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border: 1px solid var(--card-border);
    border-radius: 18px;
    padding: 18px 20px;
    box-shadow: 0 14px 40px rgba(0, 0, 0, 0.35);
    margin-bottom: 18px;
  }
  .card-title {
    font-size: 15px; font-weight: 700; margin: 0 0 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .step-badge {
    display: inline-flex; align-items: center; justify-content: center;
    width: 22px; height: 22px; border-radius: 7px; font-size: 12px; font-weight: 800;
    background: rgba(56,189,248,0.18); color: var(--accent); margin-right: 8px;
  }
  .muted { color: var(--muted); font-size: 13px; line-height: 1.5; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .btn {
    appearance: none; border: 1px solid var(--card-border); border-radius: 11px;
    background: rgba(255,255,255,0.07); color: var(--text);
    padding: 8px 14px; font-size: 13px; font-weight: 600; cursor: pointer;
    transition: all 0.15s ease;
  }
  .btn:hover:not(:disabled) { background: rgba(255,255,255,0.14); transform: translateY(-1px); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; }
  .btn-primary {
    background: linear-gradient(135deg, #0ea5e9, #6366f1); border-color: transparent;
    color: white; box-shadow: 0 6px 20px rgba(14,165,233,0.3);
  }
  .btn-primary:hover:not(:disabled) { filter: brightness(1.1); }
  .btn-danger { background: rgba(248,113,113,0.16); border-color: rgba(248,113,113,0.45); color: #fecaca; }
  .btn-sm { padding: 5px 10px; font-size: 12px; border-radius: 8px; }
  .btn-video { background: rgba(56,189,248,0.15); border-color: rgba(56,189,248,0.45); color: #bae6fd; }
  .btn-photo { background: rgba(52,211,153,0.15); border-color: rgba(52,211,153,0.45); color: #a7f3d0; }

  .mount-item {
    border: 1px solid var(--card-border); border-radius: 13px; padding: 12px 14px;
    margin-bottom: 10px; background: rgba(255,255,255,0.03); cursor: pointer;
    transition: border-color 0.15s, background 0.15s;
  }
  .mount-item.active {
    border-color: var(--accent); background: rgba(56,189,248,0.09);
  }
  .mount-name { font-weight: 700; font-size: 14px; display: flex; justify-content: space-between; align-items: center; }
  .mount-meta { font-size: 12px; color: var(--muted); margin-top: 4px; font-family: ui-monospace, SFMono-Regular, monospace; }

  .field { margin-bottom: 12px; }
  .field label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 5px; }
  input[type="text"], input[type="password"], select {
    width: 100%; background: rgba(6,10,20,0.75); border: 1px solid var(--card-border);
    border-radius: 10px; padding: 9px 12px; color: var(--text); font-size: 13px;
    outline: none;
  }
  input:focus { border-color: var(--accent); }

  .browser-box {
    border: 1px solid var(--card-border); border-radius: 12px; background: rgba(5,9,18,0.55);
    max-height: 250px; overflow-y: auto; padding: 6px;
  }
  .dir-row {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 7px 10px; border-radius: 9px; font-size: 13px;
  }
  .dir-row:hover { background: rgba(255,255,255,0.06); }
  .dir-name { cursor: pointer; flex: 1; display: flex; align-items: center; gap: 7px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .target-chip {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 9px 12px; border-radius: 11px; margin-bottom: 8px;
    background: rgba(255,255,255,0.04); border: 1px solid var(--card-border);
    font-size: 13px;
  }
  .tag-video { color: #7dd3fc; background: rgba(56,189,248,0.16); padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 700; }
  .tag-photo { color: #6ee7b7; background: rgba(52,211,153,0.16); padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 700; }

  .seg { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 12px; }
  .seg button {
    padding: 10px; border-radius: 11px; border: 1px solid var(--card-border);
    background: rgba(255,255,255,0.04); color: var(--muted); font-weight: 700; cursor: pointer;
  }
  .seg button.active {
    background: rgba(56,189,248,0.16); border-color: var(--accent); color: var(--text);
  }
  .seg button.active.priv {
    background: rgba(192,132,252,0.18); border-color: var(--purple); color: #f3e8ff;
  }

  .progress-wrap {
    height: 14px; border-radius: 999px; background: rgba(255,255,255,0.08);
    overflow: hidden; margin: 12px 0;
  }
  .progress-bar {
    height: 100%; width: 0%;
    background: linear-gradient(90deg, #38bdf8, #818cf8, #34d399);
    transition: width 0.25s ease;
  }
  .stats-grid {
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin: 14px 0;
  }
  @media (max-width: 600px) { .stats-grid { grid-template-columns: repeat(2, 1fr); } }
  .stat {
    background: rgba(255,255,255,0.04); border: 1px solid var(--card-border);
    border-radius: 12px; padding: 10px 12px;
  }
  .stat-val { font-size: 20px; font-weight: 800; color: var(--text); }
  .stat-lbl { font-size: 11px; color: var(--muted); margin-top: 2px; }

  .log-box {
    background: rgba(4, 7, 14, 0.82); border: 1px solid var(--card-border);
    border-radius: 12px; padding: 10px 12px; height: 190px; overflow-y: auto;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
    color: #b7c8e6; line-height: 1.55; white-space: pre-wrap;
  }
  .callout {
    border-radius: 12px; padding: 12px 14px; font-size: 13px; line-height: 1.55;
    background: rgba(52,211,153,0.1); border: 1px solid rgba(52,211,153,0.35); color: #d1fae5;
    margin-top: 12px; display: none;
  }
  .nav-tabs {
    display: flex; gap: 8px; padding: 6px; margin-bottom: 18px; flex-wrap: wrap;
    background: rgba(15, 23, 42, 0.72); border: 1px solid var(--card-border);
    border-radius: 16px; backdrop-filter: blur(16px);
  }
  .nav-tab {
    flex: 1; min-width: 150px; border: 1px solid transparent; border-radius: 11px;
    background: transparent; color: var(--muted); padding: 10px 16px;
    font-size: 14px; font-weight: 700; cursor: pointer; transition: all 0.15s ease;
    display: flex; align-items: center; justify-content: center; gap: 8px;
  }
  .nav-tab:hover { color: var(--text); background: rgba(255,255,255,0.05); }
  .nav-tab.active {
    color: #fff; background: linear-gradient(135deg, rgba(56,189,248,0.24), rgba(129,140,248,0.26));
    border-color: rgba(56,189,248,0.55); box-shadow: 0 4px 16px rgba(56,189,248,0.18);
  }
  .tab-panel { display: none; }
  .tab-panel.active { display: block; }
  .sched-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(420px, 1fr)); gap: 14px;
  }
  @media (max-width: 640px) { .sched-grid { grid-template-columns: 1fr; } }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div class="brand">
      <div class="logo">A</div>
      <div>
        <h1 id="uiTitle">AuraSphere · NAS 高速建庫中心</h1>
        <div class="subtitle" id="uiSubtitle">NAS 本機高速增量建庫、每日自動排程與微型差分同步，讓 Meta Quest 零負擔秒開！</div>
      </div>
    </div>
    <div class="row">
      <div class="tool-pills" id="toolPills">
        <span class="pill">偵測系統工具中...</span>
      </div>
      <button class="btn btn-sm" id="langToggleBtn" onclick="toggleUiLang()">EN / 繁中</button>
    </div>
  </div>

  <!-- Top 3-Tab Navigation -->
  <div class="nav-tabs">
    <button class="nav-tab active" id="navTabSchedules" onclick="switchTab('schedules')">
      <span id="navLblSched">⏰ 每日自動排程</span> <span class="pill ok" id="schedCountPill" style="padding:2px 8px;">0</span>
    </button>
    <button class="nav-tab" id="navTabSetup" onclick="switchTab('setup')">
      <span id="navLblSetup">⚙️ 建立 / 編輯任務</span>
    </button>
    <button class="nav-tab" id="navTabProgress" onclick="switchTab('progress')">
      <span id="navLblProgress">📊 即時進度與日誌</span> <span class="pill" id="tabProgressBadge" style="padding:2px 8px;">待命</span>
    </button>
  </div>

  <!-- TAB 1: Daily Auto-Schedules -->
  <div class="tab-panel active" id="tabPanelSchedules">
    <div class="card">
      <div class="card-title">
        <span><span class="step-badge">⏰</span><span id="schedCardTitle">已排程的每日自動增量建庫</span></span>
        <button class="btn btn-primary btn-sm" id="btnNewSched" onclick="openNewScheduleEditor()">＋ 新增 / 設定排程任務</button>
      </div>
      <div class="muted" id="schedCardHint" style="margin-bottom:14px;">
        每天到點只比對新增或刪除的異動檔案（20 萬筆通常約 20～30 秒），無異動則不改寫檔案；有異動自動產生極小差分檔，讓頭盔開機靜默秒收！
      </div>
      <div id="scheduleList" class="muted">載入排程中...</div>
    </div>
  </div>

  <!-- TAB 2: Setup / Edit Task -->
  <div class="tab-panel" id="tabPanelSetup">
    <div class="grid">
      <!-- Left Column: Mounts & Folder Picker -->
      <div>
        <div class="card">
          <div class="card-title">
            <span><span class="step-badge">1</span>選擇已掛載的 NAS SMB 共享資料夾</span>
            <div class="row">
              <button class="btn btn-sm btn-video" onclick="openNasSharePicker()">＋ 掛載 NAS 其他共享</button>
              <button class="btn btn-sm" onclick="refreshEnv()">重新偵測</button>
            </div>
          </div>
          <div class="muted" style="font-size:12px; margin-bottom:10px;">
            提示：在 Docker 模式下已直接掛載 NAS 本機硬碟；請先點選要掃描的共享磁碟，再於下方勾選子資料夾。
          </div>
          <div id="mountsList" class="muted">正在掃描已掛載的 NAS 共享...</div>

          <details style="margin-top: 10px;">
            <summary class="muted" style="cursor:pointer;">進階：手動確認或指定 NAS 主機 IP / 共享名稱（需與頭盔設定一致）</summary>
            <div class="row" style="margin-top: 10px;">
              <div class="field" style="flex:1;">
                <label>NAS 主機 IP（需與頭盔設定一致）</label>
                <input type="text" id="hostOverride" placeholder="自動從掛載資訊偵測" />
              </div>
              <div class="field" style="flex:1;">
                <label>共享資料夾名稱 (Share Name)</label>
                <input type="text" id="shareOverride" placeholder="自動從掛載資訊偵測" />
              </div>
            </div>
            <div class="field">
              <label>本機掛載路徑（預設為所選掛載點）</label>
              <input type="text" id="mountOverride" placeholder="/nas/..." />
            </div>
          </details>
        </div>

        <div class="card">
          <div class="card-title">
            <span><span class="step-badge">2</span>勾選要掃描的「影片庫」與「相片庫」資料夾</span>
            <button class="btn btn-sm" id="btnLoadExisting" onclick="loadExistingFolders()">載入既有備份資料夾</button>
          </div>

          <div class="row" style="justify-content: space-between; margin-bottom: 8px;">
            <div class="muted" id="breadcrumb">尚未選擇掛載共享</div>
            <div class="row">
              <button class="btn btn-sm" id="btnUpDir" onclick="browseUp()" disabled>上一層</button>
              <button class="btn btn-sm btn-video" onclick="addCurrentAs('VIDEO')">+ 此層設為影片庫</button>
              <button class="btn btn-sm btn-photo" onclick="addCurrentAs('PHOTO')">+ 此層設為相片庫</button>
            </div>
          </div>

          <div class="browser-box" id="dirBrowser">
            <div class="muted" style="padding: 16px; text-align:center;">請先在步驟 1 點選一個 NAS 共享資料夾</div>
          </div>

          <div style="margin-top: 14px;">
            <div class="muted" style="margin-bottom: 6px; font-weight: 600;">已排程掃描的資料夾清單：</div>
            <div id="targetsList" class="muted">尚未加入任何資料夾。點擊上方「+ 設為影片庫」或「+ 設為相片庫」加入。</div>
          </div>
        </div>
      </div>

      <!-- Right Column: Space, Options & Save/Run -->
      <div>
        <div class="card">
          <div class="card-title"><span><span class="step-badge">3</span>空間模式與效能設定</span></div>

          <div class="seg">
            <button id="btnSpaceStd" class="active" onclick="setProfile('standard')">主空間（標準同步）</button>
            <button id="btnSpacePriv" onclick="setProfile('private')">個人空間（AES-256 加密）</button>
          </div>

          <div class="field" id="pinField" style="display:none;">
            <label>個人空間 4 位數存取碼（僅在 NAS 本機用於 AES-256 加密）</label>
            <input type="password" id="pinInput" maxlength="12" placeholder="請輸入與 Quest 3 相同的存取碼" />
          </div>

          <div class="field">
            <label>備份存放共享資料夾（需與 Quest 3「選擇備份位置」一致）</label>
            <select id="syncRootSelect" onchange="updateSyncPathPreview()"></select>
          </div>

          <div class="field">
            <label>備份存放子資料夾（選填，留空則直接放在該共享根目錄底下）</label>
            <div class="row">
              <input type="text" id="syncSubPathInput" placeholder="例如：questinfuse-indexer/backup_main" style="flex:1;" oninput="updateSyncPathPreview()" />
              <button class="btn btn-sm" type="button" onclick="useBrowsedFolderAsSyncSub()">帶入左側目前路徑</button>
            </div>
            <div class="muted" id="syncPathPreview" style="font-size:11.5px; margin-top:5px; font-family:ui-monospace,monospace;"></div>
          </div>

          <div class="field">
            <label>平行運算執行緒數：<strong id="workersVal">16</strong> 執行緒（本機硬碟 / Docker 可拉高至 16~24）</label>
            <input type="range" id="workersRange" min="2" max="32" value="16" style="width:100%;" oninput="document.getElementById('workersVal').textContent=this.value" />
          </div>

          <div style="display:flex; flex-direction:column; gap:8px; margin-bottom:16px; font-size:13px; color:var(--muted);">
            <label style="display:flex; align-items:center; gap:8px; cursor:pointer; color:#a7f3d0;">
              <input type="checkbox" id="indexOnly" checked onchange="updateSyncPathPreview()" />
              <strong>僅建高速索引（推薦主空間 Synology Photos：免搬 5GB 縮圖，頭盔直吃 @eaDir）</strong>
            </label>
            <label style="display:flex; align-items:center; gap:8px; cursor:pointer; color:#bae6fd;">
              <input type="checkbox" id="skipFfprobeWithPoster" checked />
              <strong>已有 poster.jpg / .nfo 時跳過 ffprobe（推薦個人空間 MDCx：每秒數百部！）</strong>
            </label>
            <label style="display:flex; align-items:center; gap:8px; cursor:pointer;">
              <input type="checkbox" id="skipExifGps" />
              略過 EXIF / GPS 地圖定位掃描（個人空間不需要世界地圖時勾選，速度再翻倍）
            </label>
            <label style="display:flex; align-items:center; gap:8px; cursor:pointer;">
              <input type="checkbox" id="useGzip" checked onchange="updateSyncPathPreview()" />
              啟用 GZIP 壓縮索引檔（20 萬筆 80MB → ~5MB，頭盔秒速匯入）
            </label>
            <label style="display:flex; align-items:center; gap:8px; cursor:pointer;">
              <input type="checkbox" id="forceRebuild" />
              強制重新產生既有縮圖（預設自動略過 NAS 已存在的縮圖）
            </label>
          </div>

          <div style="padding:12px; border:1px solid rgba(56,189,248,0.28); border-radius:12px; background:rgba(56,189,248,0.06); margin-bottom:12px;">
            <div style="font-size:13px; font-weight:700; margin-bottom:8px; color:#e0f2fe;">⏰ 儲存為每日自動排程（推薦）</div>
            <div class="row">
              <input type="text" id="schedName" placeholder="排程名稱（例：主空間）" style="flex:1; min-width:140px;" />
              <label style="font-size:13px; color:var(--muted);">每天</label>
              <input type="time" id="schedTime" value="03:00" style="width:118px;" />
              <button class="btn btn-primary" onclick="saveCurrentAsSchedule()">儲存排程</button>
            </div>
          </div>

          <div class="row">
            <button class="btn" id="btnStart" style="flex:1; padding:11px;" onclick="startIndexing()">
              僅立即手動執行一次
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- TAB 3: Live Progress & Logs -->
  <div class="tab-panel" id="tabPanelProgress">
    <div class="card">
      <div class="card-title">
        <span><span class="step-badge">📊</span>即時建庫進度儀表板</span>
        <div class="row">
          <span class="pill" id="statePill">待命中</span>
          <button class="btn btn-danger btn-sm" id="btnCancel" onclick="cancelIndexing()" disabled>
            暫停並保存進度
          </button>
        </div>
      </div>

      <div id="statusMessage" class="muted">目前無執行中的任務；您可在「每日自動排程」按「立即執行」或等待每日排程自動啟動。</div>

      <div class="progress-wrap"><div class="progress-bar" id="progressBar"></div></div>
      <div class="row" style="justify-content: space-between; font-size:12px; color:var(--muted);">
        <span id="progressPct">0.0%</span>
        <span id="speedText">速度：-- 筆/秒 · 預計剩餘：--</span>
      </div>

      <div class="stats-grid">
        <div class="stat"><div class="stat-val" id="stProcessed">0 / 0</div><div class="stat-lbl">已處理 / 總數</div></div>
        <div class="stat"><div class="stat-val" id="stGenerated" style="color:var(--accent);">0</div><div class="stat-lbl">新產生縮圖</div></div>
        <div class="stat"><div class="stat-val" id="stSkipped" style="color:var(--green);">0</div><div class="stat-lbl">略過既有縮圖</div></div>
        <div class="stat"><div class="stat-val" id="stGps" style="color:var(--amber);">0</div><div class="stat-lbl">含 GPS 定位</div></div>
      </div>

      <div class="muted" style="font-size:12px; margin-bottom:6px;">目前檔案：<span id="curFile">--</span></div>
      <div class="log-box" id="logBox" style="height: 340px;">等待開始...</div>

      <div class="callout" id="doneCallout">
        <strong>建庫完成！</strong>頭盔開啟時會自動靜默檢查 NAS 新版索引（或前往 <strong>媒體庫管理 → 從 NAS 還原</strong> 立即手動套用）！
      </div>
    </div>
  </div>
</div>

<script>
let state = {
  mounts: [],
  selectedMount: null,
  currentSubPath: "",
  profile: "standard",
  targets: [],
  pollingTimer: null,
};

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

async function refreshEnv() {
  try {
    const data = await api("/api/env");
    renderTools(data.tools);
    state.mounts = data.mounts || [];
    const maxCpu = Math.max(8, Math.min(32, (data.tools.cpu_count || 8) * 2));
    const range = document.getElementById("workersRange");
    range.max = maxCpu;
    const rec = Math.min(maxCpu, Math.max(8, data.tools.is_docker ? 16 : (data.tools.cpu_count || 8)));
    range.value = rec;
    document.getElementById("workersVal").textContent = rec;
    renderMounts();
    if (!state.selectedMount && state.mounts.length > 0) {
      selectMount(state.mounts[0]);
    }
  } catch (e) {
    document.getElementById("mountsList").textContent = "偵測失敗：" + e.message;
  }
}

function renderTools(t) {
  const pills = [];
  if (t.is_docker) pills.push(`<span class="pill ok">Synology Docker 本機硬碟高速模式</span>`);
  pills.push(`<span class="pill ok">${t.cpu_count} 核心 CPU</span>`);
  pills.push(`<span class="pill ok">純 Python 64KB EXIF ✓</span>`);
  if (t.has_pillow) pills.push(`<span class="pill ok">Pillow 本機壓縮 ✓</span>`);
  else if (t.sips) pills.push(`<span class="pill ok">sips ✓</span>`);
  pills.push(`<span class="pill ${t.ffmpeg ? 'ok' : 'warn'}">ffmpeg ${t.ffmpeg ? '✓' : '缺'}</span>`);
  pills.push(`<span class="pill ${t.has_cryptography ? 'ok' : 'warn'}">AES-256 ${t.has_cryptography ? '✓' : '缺'}</span>`);
  document.getElementById("toolPills").innerHTML = pills.join("");
}

function renderMounts() {
  const box = document.getElementById("mountsList");
  const syncSel = document.getElementById("syncRootSelect");
  const prevSync = syncSel.value;
  if (!state.mounts.length) {
    box.innerHTML = `<div class="muted">目前尚未偵測到已掛載的 SMB 共享資料夾。<br/>請點擊右上角 <strong>「＋ 掛載 NAS 其他共享」</strong> 或在 Finder 按 <strong>⌘K</strong> 連線至 NAS，再點「重新偵測」。</div>`;
    syncSel.innerHTML = `<option value="">（尚未掛載共享）</option>`;
    return;
  }
  syncSel.innerHTML = state.mounts.map(m =>
    `<option value="${escapeHtml(m.mountPath)}">${escapeHtml(m.shareName)} (${escapeHtml(m.shareKey)})</option>`
  ).join("");
  if (prevSync && state.mounts.some(m => m.mountPath === prevSync)) {
    syncSel.value = prevSync;
  } else if (state.selectedMount) {
    syncSel.value = state.selectedMount.mountPath;
  }
  updateSyncPathPreview();
  box.innerHTML = state.mounts.map((m, idx) => {
    const active = state.selectedMount && state.selectedMount.mountPath === m.mountPath ? "active" : "";
    const badges = [];
    if (m.hasStandardBackup) badges.push(`<span class="pill ok">已有主空間備份 (${m.existingStandardThumbs} 縮圖)</span>`);
    if (m.hasPrivateBackup) badges.push(`<span class="pill" style="color:#e9d5ff;border-color:rgba(192,132,252,0.4);">已有加密備份 (${m.existingPrivateThumbs})</span>`);
    const resolvedNote = (m.rawHost && m.rawHost !== m.host) ? ` (原 ${m.rawHost} → 自動轉 IP)` : "";
    return `<div class="mount-item ${active}" onclick="selectMountByIdx(${idx})">
      <div class="mount-name">
        <span>📁 ${escapeHtml(m.shareName)}</span>
        <div class="row">${badges.join("")}</div>
      </div>
      <div class="mount-meta">SMB: ${escapeHtml(m.shareKey)}${escapeHtml(resolvedNote)} · 本機: ${escapeHtml(m.mountPath)}</div>
    </div>`;
  }).join("");
}

async function openNasSharePicker() {
  const defaultHost = document.getElementById("hostOverride").value.trim() || (state.selectedMount ? state.selectedMount.host : "");
  const host = prompt("請輸入 NAS 主機 IP 或名稱（將會呼叫 macOS Finder 顯示該 NAS 上所有共享資料夾供您勾選掛載）：", defaultHost);
  if (!host || !host.trim()) return;
  try {
    await api("/api/open-smb-picker", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ host: host.trim() }),
    });
  } catch (e) {
    alert("開啟 Finder 失敗：" + e.message);
  }
}

function selectMountByIdx(idx) {
  if (state.mounts[idx]) selectMount(state.mounts[idx]);
}

function selectMount(m) {
  state.selectedMount = m;
  state.currentSubPath = "";
  document.getElementById("hostOverride").value = m.host;
  document.getElementById("shareOverride").value = m.shareName;
  document.getElementById("mountOverride").value = m.mountPath;
  renderMounts();
  browseDir("");
}

async function browseDir(subPath) {
  const mountPath = document.getElementById("mountOverride").value.trim() || (state.selectedMount ? state.selectedMount.mountPath : "");
  if (!mountPath) return;
  state.currentSubPath = subPath;
  document.getElementById("breadcrumb").textContent = subPath ? (`/${subPath}`) : "/（共享根目錄）";
  document.getElementById("btnUpDir").disabled = !subPath;
  const box = document.getElementById("dirBrowser");
  box.innerHTML = `<div class="muted" style="padding:12px;">讀取資料夾中...</div>`;
  try {
    const q = new URLSearchParams({ mount: mountPath, subPath });
    const data = await api("/api/browse?" + q.toString());
    if (!data.dirs.length) {
      box.innerHTML = `<div class="muted" style="padding:14px; text-align:center;">此層沒有子資料夾（可直接點上方按鈕把此層加入影片庫或相片庫）</div>`;
      return;
    }
    box.innerHTML = data.dirs.map(d => `
      <div class="dir-row">
        <div class="dir-name" onclick="browseDir('${escapeJs(d.subPath)}')">📂 ${escapeHtml(d.name)}</div>
        <div class="row">
          <button class="btn btn-sm btn-video" onclick="addTarget('${escapeJs(d.subPath)}','VIDEO','${escapeJs(d.name)}')">+ 影片庫</button>
          <button class="btn btn-sm btn-photo" onclick="addTarget('${escapeJs(d.subPath)}','PHOTO','${escapeJs(d.name)}')">+ 相片庫</button>
        </div>
      </div>
    `).join("");
  } catch (e) {
    box.innerHTML = `<div class="muted" style="padding:12px;color:var(--red);">讀取失敗：${escapeHtml(e.message)}</div>`;
  }
}

function browseUp() {
  if (!state.currentSubPath) return;
  const parts = state.currentSubPath.split("/").filter(Boolean);
  parts.pop();
  browseDir(parts.join("/"));
}

function addCurrentAs(contentType) {
  const label = state.currentSubPath ? state.currentSubPath.split("/").pop() : (document.getElementById("shareOverride").value.trim() || "共享根目錄");
  addTarget(state.currentSubPath, contentType, label);
}

function addTarget(subPath, contentType, label) {
  const mountPath = document.getElementById("mountOverride").value.trim();
  const host = document.getElementById("hostOverride").value.trim();
  const shareName = document.getElementById("shareOverride").value.trim();
  if (!mountPath || !host || !shareName) {
    alert("請先選擇一個已掛載的 NAS 共享資料夾。");
    return;
  }
  const cleanSub = (subPath || "").replace(/^\/+|\/+$/g, "");
  const exists = state.targets.some(t =>
    t.mountPath === mountPath && t.subPath.toLowerCase() === cleanSub.toLowerCase() && t.contentType === contentType
  );
  if (exists) return;
  state.targets.push({ mountPath, host, shareName, subPath: cleanSub, contentType, label: label || cleanSub || shareName });
  renderTargets();
}

function removeTarget(idx) {
  state.targets.splice(idx, 1);
  renderTargets();
}

function renderTargets() {
  const box = document.getElementById("targetsList");
  if (!state.targets.length) {
    box.innerHTML = `<div class="muted">尚未加入任何資料夾。</div>`;
    return;
  }
  box.innerHTML = state.targets.map((t, i) => `
    <div class="target-chip">
      <div>
        <span class="${t.contentType === 'PHOTO' ? 'tag-photo' : 'tag-video'}">${t.contentType === 'PHOTO' ? '相片庫' : '影片庫'}</span>
        <strong style="margin-left:6px;">${escapeHtml(t.label)}</strong>
        <span class="muted" style="margin-left:6px;">${escapeHtml(t.host + '/' + t.shareName + (t.subPath ? '/' + t.subPath : ''))}</span>
      </div>
      <button class="btn btn-sm" onclick="removeTarget(${i})">移除</button>
    </div>
  `).join("");
}

function setProfile(p) {
  state.profile = p;
  document.getElementById("btnSpaceStd").className = p === "standard" ? "active" : "";
  document.getElementById("btnSpacePriv").className = p === "private" ? "active priv" : "";
  document.getElementById("pinField").style.display = p === "private" ? "block" : "none";
  // Auto-apply optimal speed presets for Main Space (Synology @eaDir) vs Personal Space (MDCx posters)!
  if (p === "private") {
    document.getElementById("indexOnly").checked = false;
    document.getElementById("skipExifGps").checked = true;
    document.getElementById("skipFfprobeWithPoster").checked = true;
  } else {
    document.getElementById("indexOnly").checked = true;
    document.getElementById("skipExifGps").checked = false;
    document.getElementById("skipFfprobeWithPoster").checked = true;
  }
  updateSyncPathPreview();
}

function useBrowsedFolderAsSyncSub() {
  if (state.selectedMount) {
    const syncSel = document.getElementById("syncRootSelect");
    syncSel.value = state.selectedMount.mountPath;
  }
  document.getElementById("syncSubPathInput").value = state.currentSubPath || "";
  updateSyncPathPreview();
}

function updateSyncPathPreview() {
  const mount = document.getElementById("syncRootSelect").value.trim();
  const sub = document.getElementById("syncSubPathInput").value.trim().replace(/^\/+|\/+$/g, "");
  const useGz = document.getElementById("useGzip") ? document.getElementById("useGzip").checked : true;
  const file = state.profile === "private"
    ? "_QuestInfuseSync/sync_meta.dat"
    : (useGz ? "_QuestInfuseSync/library_backup.json.gz" : "_QuestInfuseSync/library_backup.json");
  const el = document.getElementById("syncPathPreview");
  if (!mount) {
    el.textContent = "";
    return;
  }
  el.textContent = "實際寫入路徑：" + mount + (sub ? "/" + sub : "") + "/" + file;
}

async function loadExistingFolders() {
  const mountPath = document.getElementById("syncRootSelect").value.trim() || document.getElementById("mountOverride").value.trim();
  const syncSubPath = document.getElementById("syncSubPathInput").value.trim().replace(/^\/+|\/+$/g, "");
  if (!mountPath) { alert("請先選擇 NAS 共享資料夾。"); return; }
  const pin = state.profile === "private" ? document.getElementById("pinInput").value.trim() : null;
  try {
    const data = await api("/api/load-backup-folders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ syncRootMount: mountPath, syncSubPath, profile: state.profile, pin }),
    });
    if (!data.folders.length) {
      alert("既有備份中尚未紀錄資料夾清單，請直接從上方勾選。");
      return;
    }
    let added = 0;
    for (const f of data.folders) {
      const m = state.mounts.find(x => x.shareKey.toLowerCase() === f.shareKey.toLowerCase());
      if (m) {
        const cleanSub = (f.rootSubPath || "").replace(/^\/+|\/+$/g, "");
        const dup = state.targets.some(t => t.mountPath === m.mountPath && t.subPath.toLowerCase() === cleanSub.toLowerCase() && t.contentType === f.contentType);
        if (!dup) {
          state.targets.push({
            mountPath: m.mountPath,
            host: m.host,
            shareName: m.shareName,
            subPath: cleanSub,
            contentType: f.contentType || "VIDEO",
            label: f.label || cleanSub || m.shareName,
          });
          added++;
        }
      }
    }
    renderTargets();
    alert(`已從既有備份自動匯入 ${added} 個資料夾（共偵測到 ${data.folders.length} 個來源）。`);
  } catch (e) {
    alert("讀取既有備份失敗：" + e.message);
  }
}

async function startIndexing() {
  const syncRootMount = document.getElementById("syncRootSelect").value.trim() || document.getElementById("mountOverride").value.trim();
  const syncSubPath = document.getElementById("syncSubPathInput").value.trim().replace(/^\/+|\/+$/g, "");
  if (!syncRootMount) { alert("請先選擇目標 NAS 共享資料夾。"); return; }
  if (!state.targets.length) { alert("請至少加入一個影片庫或相片庫資料夾。"); return; }
  const pin = state.profile === "private" ? document.getElementById("pinInput").value.trim() : null;
  if (state.profile === "private" && (!pin || pin.length < 4)) {
    alert("個人空間請輸入至少 4 位數存取碼。");
    return;
  }
  document.getElementById("doneCallout").style.display = "none";
  try {
    await api("/api/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        syncRootMount,
        syncSubPath,
        profile: state.profile,
        pin,
        workers: parseInt(document.getElementById("workersRange").value, 10) || 16,
        forceRebuildThumbs: document.getElementById("forceRebuild").checked,
        indexOnly: document.getElementById("indexOnly").checked,
        skipExifGps: document.getElementById("skipExifGps").checked,
        skipFfprobeWhenPosterExists: document.getElementById("skipFfprobeWithPoster").checked,
        useGzip: document.getElementById("useGzip").checked,
        targets: state.targets,
      }),
    });
    switchTab("progress");
    startPolling();
  } catch (e) {
    alert("無法啟動：" + e.message);
  }
}

async function cancelIndexing() {
  await api("/api/cancel", { method: "POST" });
}

function startPolling() {
  if (state.pollingTimer) clearInterval(state.pollingTimer);
  pollProgress();
  state.pollingTimer = setInterval(pollProgress, 650);
}

async function pollProgress() {
  try {
    const p = await api("/api/progress");
    const running = p.state === "running";
    document.getElementById("btnStart").disabled = running;
    document.getElementById("btnCancel").disabled = !running;
    document.getElementById("statusMessage").textContent = p.message || "";
    document.getElementById("progressBar").style.width = (p.percent || 0) + "%";
    document.getElementById("progressPct").textContent = `${p.percent || 0}% · 已耗時 ${formatDuration(p.elapsedSec)}`;
    document.getElementById("speedText").textContent = running
      ? `速度：${p.itemsPerSec || 0} 筆/秒 · 預計剩餘：${p.etaSec > 0 ? formatDuration(p.etaSec) : '計算中'}`
      : `平均速度：${p.itemsPerSec || 0} 筆/秒`;

    document.getElementById("stProcessed").textContent = `${p.processedFiles} / ${p.totalFiles}`;
    document.getElementById("stGenerated").textContent = p.thumbsGenerated;
    document.getElementById("stSkipped").textContent = p.thumbsSkipped;
    document.getElementById("stGps").textContent = p.gpsFound;
    document.getElementById("curFile").textContent = p.currentFile || "--";

    const pill = document.getElementById("statePill");
    const labelMap = { idle: "待命中", running: "高速運算中", completed: "已完成", cancelled: "已暫停並存檔", error: "發生錯誤" };
    pill.textContent = labelMap[p.state] || p.state;
    pill.className = "pill " + (p.state === "completed" ? "ok" : p.state === "running" ? "ok" : p.state === "error" ? "warn" : "");
    const tabBadge = document.getElementById("tabProgressBadge");
    if (tabBadge) {
      tabBadge.textContent = running ? `${p.percent || 0}%` : (labelMap[p.state] || "待命");
      tabBadge.className = "pill " + (running || p.state === "completed" ? "ok" : p.state === "error" ? "warn" : "");
    }

    const logBox = document.getElementById("logBox");
    if (p.logs && p.logs.length) {
      logBox.textContent = p.logs.join("\n");
      logBox.scrollTop = logBox.scrollHeight;
    }

    if (p.state === "completed") {
      document.getElementById("doneCallout").style.display = "block";
    }
    if (!running && state.pollingTimer) {
      clearInterval(state.pollingTimer);
      state.pollingTimer = null;
      refreshEnv();
      refreshSchedules();
    }
  } catch (e) {
    // ignore transient poll error
  }
}

function formatDuration(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  if (s < 60) return s + " 秒";
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m} 分 ${r} 秒`;
}
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}
function escapeJs(s) {
  return String(s).replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

function buildJobPayloadFromUi() {
  const syncRootMount = (document.getElementById("syncRootSelect").value || "").trim() || (document.getElementById("mountOverride").value || "").trim();
  const syncSubPath = (document.getElementById("syncSubPathInput").value || "").trim().replace(/^\/+|\/+$/g, "");
  const pin = state.profile === "private" ? document.getElementById("pinInput").value.trim() : null;
  return {
    syncRootMount,
    syncSubPath,
    profile: state.profile,
    pin,
    workers: parseInt(document.getElementById("workersRange").value, 10) || 16,
    forceRebuildThumbs: document.getElementById("forceRebuild").checked,
    indexOnly: document.getElementById("indexOnly").checked,
    skipExifGps: document.getElementById("skipExifGps").checked,
    skipFfprobeWhenPosterExists: document.getElementById("skipFfprobeWithPoster").checked,
    useGzip: document.getElementById("useGzip").checked,
    targets: state.targets,
  };
}

function switchTab(tab) {
  const map = {
    schedules: ["navTabSchedules", "tabPanelSchedules"],
    setup: ["navTabSetup", "tabPanelSetup"],
    progress: ["navTabProgress", "tabPanelProgress"],
  };
  Object.entries(map).forEach(([k, [btnId, panelId]]) => {
    document.getElementById(btnId).classList.toggle("active", k === tab);
    document.getElementById(panelId).classList.toggle("active", k === tab);
  });
}

function openNewScheduleEditor() {
  switchTab("setup");
}

async function refreshSchedules() {
  try {
    const data = await api("/api/schedules");
    const jobs = data.jobs || [];
    state.savedSchedules = jobs;
    document.getElementById("schedCountPill").textContent = `${jobs.length}`;
    const box = document.getElementById("scheduleList");
    if (!jobs.length) {
      box.innerHTML = `<div class="muted" style="padding:18px; text-align:center;">尚未設定每日排程。請點右上角「＋ 新增 / 設定排程任務」建立您的第一個自動排程！</div>`;
      if (!state.initializedTab) {
        state.initializedTab = true;
        switchTab("setup");
      }
      return;
    }
    state.initializedTab = true;
    box.innerHTML = `<div class="sched-grid">` + jobs.map(j => {
      const targetBadges = (j.targets || []).map(t => {
        const isPhoto = String(t.contentType || "").toUpperCase() === "PHOTO";
        const pathTxt = [t.shareName, t.subPath].filter(Boolean).join("/");
        return `<span class="pill ${isPhoto ? 'ok' : ''}" style="font-size:11.5px; padding:3px 9px;">${isPhoto ? '相片庫' : '影片庫'}：${escapeHtml(pathTxt || t.label || '')}</span>`;
      }).join("");
      return `
      <div style="padding:14px 16px; border:1px solid var(--card-border); border-radius:14px; background:rgba(255,255,255,0.035); display:flex; flex-direction:column; gap:10px;">
        <div class="row" style="justify-content:space-between;">
          <div class="row" style="gap:6px;">
            <strong style="font-size:15px;">${escapeHtml(j.name)}</strong>
            <span class="pill ${j.enabled ? 'ok' : 'warn'}">每天 ${escapeHtml(j.runTime)} · ${j.enabled ? '已啟用' : '已停用'}</span>
            <span class="pill">${j.profile === 'private' ? '加密空間' : '主空間'}</span>
          </div>
        </div>
        ${targetBadges ? `<div class="row" style="gap:6px;">${targetBadges}</div>` : ''}
        <div class="muted" style="font-size:12px; line-height:1.6;">
          <div>備份位置：<code>${escapeHtml(j.syncSubPath || '(根目錄)')}</code></div>
          <div>上次執行：${escapeHtml(j.lastRunAt || '尚未執行')}</div>
          ${j.lastRunSummary ? `<div style="color:#cbd5e1; margin-top:2px;">${escapeHtml(j.lastRunSummary)}</div>` : ''}
        </div>
        <div class="row" style="gap:6px; margin-top:auto; padding-top:4px;">
          <button class="btn btn-sm" onclick="loadScheduleIntoForm('${escapeJs(j.id)}')">載入編輯</button>
          <button class="btn btn-sm" onclick="toggleSchedule('${escapeJs(j.id)}', ${!j.enabled})">${j.enabled ? '停用' : '啟用'}</button>
          <button class="btn btn-sm btn-primary" onclick="runScheduleNow('${escapeJs(j.id)}')">立即執行</button>
          <button class="btn btn-sm btn-danger" style="margin-left:auto;" onclick="deleteSchedule('${escapeJs(j.id)}')">刪除</button>
        </div>
      </div>
    `;
    }).join("") + `</div>`;
  } catch (e) {
    document.getElementById("scheduleList").textContent = "載入排程失敗：" + e.message;
  }
}

function loadScheduleIntoForm(id) {
  const j = (state.savedSchedules || []).find(x => x.id === id);
  if (!j) return;
  setProfile(j.profile === "private" ? "private" : "standard");
  if (j.syncRootMount) {
    const sel = document.getElementById("syncRootSelect");
    if (Array.from(sel.options).some(o => o.value === j.syncRootMount)) {
      sel.value = j.syncRootMount;
    }
  }
  document.getElementById("syncSubPathInput").value = j.syncSubPath || "";
  document.getElementById("workersRange").value = j.workers || 16;
  document.getElementById("workersVal").textContent = j.workers || 16;
  document.getElementById("indexOnly").checked = !!j.indexOnly;
  document.getElementById("skipExifGps").checked = !!j.skipExifGps;
  document.getElementById("skipFfprobeWithPoster").checked = j.skipFfprobeWhenPosterExists !== false;
  document.getElementById("useGzip").checked = j.useGzip !== false;
  document.getElementById("schedName").value = j.name || "";
  document.getElementById("schedTime").value = j.runTime || "03:00";
  state.targets = (j.targets || []).map(t => ({ ...t }));
  renderTargets();
  updateSyncPathPreview();
  switchTab("setup");
  window.scrollTo({ top: 0, behavior: "smooth" });
}

async function saveCurrentAsSchedule() {
  if (!state.targets.length) { alert("請先在左側加入至少一個要掃描的資料夾。"); return; }
  const payload = buildJobPayloadFromUi();
  if (!payload.syncRootMount) { alert("請先選擇備份目標磁碟。"); return; }
  if (payload.profile === "private" && (!payload.pin || payload.pin.length < 4)) {
    alert("請輸入 4 位數存取碼。"); return;
  }
  const name = (document.getElementById("schedName").value || "").trim() ||
    (payload.profile === "private" ? "加密空間每日自動更新" : "主空間每日自動更新");
  const runTime = document.getElementById("schedTime").value || "03:00";
  try {
    await api("/api/schedules/upsert", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, runTime, enabled: true, jobConfig: payload }),
    });
    document.getElementById("schedName").value = "";
    await refreshSchedules();
    switchTab("schedules");
  } catch (e) {
    alert("儲存排程失敗：" + e.message);
  }
}

async function toggleSchedule(id, enabled) {
  await api("/api/schedules/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id, enabled }),
  });
  await refreshSchedules();
}

async function deleteSchedule(id) {
  if (!confirm("確定刪除此每日排程？")) return;
  await api("/api/schedules/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id }),
  });
  await refreshSchedules();
}

async function runScheduleNow(id) {
  try {
    await api("/api/schedules/run-now", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id }),
    });
    switchTab("progress");
    startPolling();
  } catch (e) {
    alert("無法立即執行：" + e.message);
  }
}

let uiLang = localStorage.getItem("aurasphere_ui_lang") || ((navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en");
const UI_I18N = {
  en: {
    uiTitle: "AuraSphere · NAS Fast Indexer",
    uiSubtitle: "Local NAS high-speed incremental indexing, daily auto-schedules & micro delta sync for instant VR browsing!",
    navLblSched: "⏰ Daily Schedules",
    navLblSetup: "⚙️ Setup / Edit Task",
    navLblProgress: "📊 Live Progress & Logs",
    schedCardTitle: "Scheduled Daily Incremental Indexers",
    btnNewSched: "+ Add / Configure Schedule",
    schedCardHint: "Checks only newly added or removed files each day (~20-30s for 200k items). Skips rewriting if unchanged, or generates a tiny delta file for instant silent headset sync!",
    btnSpaceStd: "Main Space (Standard Sync)",
    btnSpacePriv: "Private Space (AES-256 Encrypted)",
    btnStart: "Run Once Manually Now",
    btnCancel: "Pause & Save Checkpoint",
    langToggleBtn: "🌐 中文",
  },
  zh: {
    uiTitle: "AuraSphere · NAS 高速建庫中心",
    uiSubtitle: "NAS 本機高速增量建庫、每日自動排程與微型差分同步，讓 Meta Quest 零負擔秒開！",
    navLblSched: "⏰ 每日自動排程",
    navLblSetup: "⚙️ 建立 / 編輯任務",
    navLblProgress: "📊 即時進度與日誌",
    schedCardTitle: "已排程的每日自動增量建庫",
    btnNewSched: "＋ 新增 / 設定排程任務",
    schedCardHint: "每天到點只比對新增或刪除的異動檔案（20 萬筆通常約 20～30 秒），無異動則不改寫檔案；有異動自動產生極小差分檔，讓頭盔開機靜默秒收！",
    btnSpaceStd: "主空間（標準同步）",
    btnSpacePriv: "個人空間（AES-256 加密）",
    btnStart: "僅立即手動執行一次",
    btnCancel: "暫停並保存進度",
    langToggleBtn: "🌐 EN",
  }
};
function applyUiLang() {
  const dict = UI_I18N[uiLang] || UI_I18N.en;
  document.title = dict.uiTitle;
  for (const [id, text] of Object.entries(dict)) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  }
}
function toggleUiLang() {
  uiLang = uiLang === "zh" ? "en" : "zh";
  localStorage.setItem("aurasphere_ui_lang", uiLang);
  applyUiLang();
}

applyUiLang();
refreshEnv();
refreshSchedules();
pollProgress();
</script>
</body>
</html>
"""


class IndexerRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Keep terminal output crisp
        pass

    def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 2 * 1024 * 1024:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._send_html(HTML_PAGE)
            return
        if path == "/api/env":
            mounts = [m.to_dict() for m in discover_smb_mounts()]
            self._send_json({"tools": detect_system_tools(), "mounts": mounts})
            return
        if path == "/api/browse":
            mount = (qs.get("mount") or [""])[0]
            sub = (qs.get("subPath") or [""])[0]
            if not mount or not Path(mount).is_dir():
                self._send_json({"error": "無效的掛載路徑"}, status=HTTPStatus.BAD_REQUEST)
                return
            dirs = list_subdirectories(mount, sub)
            self._send_json({"dirs": dirs})
            return
        if path == "/api/progress":
            self._send_json(INDEXER.get_progress())
            return
        if path == "/api/schedules":
            self._send_json({"jobs": SCHEDULER.list_public_jobs()})
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"error": f"JSON 格式錯誤：{exc}"}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/open-smb-picker":
            host = str(body.get("host") or "").strip().removeprefix("smb://").strip("/")
            if not host or not re.match(r"^[A-Za-z0-9._:\-]+$", host):
                self._send_json({"error": "請輸入有效的 NAS 主機 IP 或名稱"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                subprocess.Popen(["open", f"smb://{host}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._send_json({"opened": f"smb://{host}"})
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path == "/api/load-backup-folders":
            sync_root = str(body.get("syncRootMount") or "").strip()
            sync_sub = str(body.get("syncSubPath") or "").strip()
            profile = str(body.get("profile") or "standard").strip().lower()
            pin = body.get("pin")
            try:
                snap = load_existing_backup(sync_root, profile, pin, sync_sub_path=sync_sub)
                if not snap:
                    self._send_json({"folders": []})
                    return
                self._send_json({"folders": snap.get("folderSources") or []})
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/start":
            if INDEXER.is_running():
                self._send_json({"error": "目前已有建庫任務正在執行中。"}, status=HTTPStatus.CONFLICT)
                return
            cfg = _build_job_config_from_dict(body)
            INDEXER.start_async(cfg)
            self._send_json({"started": True})
            return

        if path == "/api/cancel":
            INDEXER.cancel()
            self._send_json({"cancelled": True})
            return

        if path == "/api/schedules/upsert":
            try:
                job = SCHEDULER.upsert_job(
                    name=str(body.get("name") or ""),
                    run_time=str(body.get("runTime") or "03:00"),
                    enabled=bool(body.get("enabled", True)),
                    job_config_dict=body.get("jobConfig") or {},
                    job_id=body.get("id"),
                )
                self._send_json({"saved": True, "job": job})
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/schedules/toggle":
            ok = SCHEDULER.set_enabled(str(body.get("id") or ""), bool(body.get("enabled", True)))
            self._send_json({"updated": ok})
            return

        if path == "/api/schedules/delete":
            ok = SCHEDULER.delete_job(str(body.get("id") or ""))
            self._send_json({"deleted": ok})
            return

        if path == "/api/schedules/run-now":
            if INDEXER.is_running():
                self._send_json({"error": "目前已有建庫任務正在執行中。"}, status=HTTPStatus.CONFLICT)
                return
            ok = SCHEDULER.run_job_async(str(body.get("id") or ""))
            if not ok:
                self._send_json({"error": "找不到該排程或系統忙碌中"}, status=HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"started": True})
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def find_free_port(bind_host: str, preferred: int = 8765) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((bind_host, port))
                return int(s.getsockname()[1])
            except OSError:
                continue
    return preferred


def main() -> None:
    is_docker = bool(os.environ.get("DOCKER_NAS_ROOT"))
    default_bind = "0.0.0.0" if is_docker else "127.0.0.1"
    parser = argparse.ArgumentParser(description="AuraSphere NAS Fast Indexer (Docker / Mac Web Dashboard)")
    parser.add_argument("--bind", type=str, default=default_bind, help="監聽位址（Mac 預設 127.0.0.1，Docker 預設 0.0.0.0）")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")), help="網頁伺服器埠號（預設 8765）")
    parser.add_argument("--no-browser", action="store_true", help="啟動後不自動開啟瀏覽器")
    args = parser.parse_args()

    port = args.port if is_docker else find_free_port(args.bind, args.port)
    url = f"http://127.0.0.1:{port}"
    SCHEDULER.start()
    server = ReusableThreadingHTTPServer((args.bind, port), IndexerRequestHandler)

    print("=" * 64)
    print("  AuraSphere · NAS Fast Indexer v2 Started!")
    if is_docker:
        print(f"  Docker 模式運行中：請用瀏覽器開啟 http://<您的NAS_IP>:{port}")
    else:
        print(f"  請在瀏覽器開啟：{url}")
    print("=" * 64)

    if not args.no_browser and not is_docker:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在關閉伺服器...")
    finally:
        SCHEDULER.stop()
        server.server_close()


if __name__ == "__main__":
    main()
