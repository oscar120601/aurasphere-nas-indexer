#!/usr/bin/env python3
"""
End-to-end & byte-compatibility test suite for QuestInfuseVR Mac High-Speed Indexer.
Verifies exact parity with Android Kotlin `LibrarySyncManager.kt`, `LocalArtworkCache.kt`,
`VrFormatParser.kt`, `MediaSpecParser.kt`, and `MediaLocationExtractor.kt`.
"""

import gzip
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from indexer_engine import (
    CRYPTO_MAGIC,
    CRYPTO_VERSION,
    PRIVATE_BACKUP_REL,
    PRIVATE_THUMBS_REL,
    STANDARD_BACKUP_GZ_REL,
    STANDARD_BACKUP_REL,
    STANDARD_DELTA_GZ_REL,
    STANDARD_MANIFEST_REL,
    STANDARD_THUMBS_REL,
    FolderTarget,
    IndexJobConfig,
    MacLibraryIndexer,
    decrypt_bytes_qis2,
    detect_vr_format,
    encrypt_bytes_qis2,
    find_synology_prebuilt_thumb,
    load_existing_backup,
    make_item_id,
    make_share_key,
    parse_media_specs,
    poster_cache_filename,
    remote_artwork_filename,
    resolve_offline_location_name,
)
from web_server import DailyScheduleManager


class MacIndexerCompatibilityTest(unittest.TestCase):
    def test_share_key_item_id_and_poster_hash_match_kotlin(self) -> None:
        share_key = make_share_key("smb://192.168.1.99/", "/MediaShare/")
        self.assertEqual(share_key, "192.168.1.99/mediashare")

        item_id = make_item_id(share_key, "Trips/Tokyo/IMG_0001.jpg")
        self.assertEqual(item_id, "192.168.1.99/mediashare::Trips/Tokyo/IMG_0001.jpg")

        expected_photo_hash = (
            hashlib.sha256("192.168.1.99/mediashare::POSTER::Trips/Tokyo/IMG_0001.jpg".encode("utf-8")).hexdigest()
            + ".jpg"
        )
        self.assertEqual(
            poster_cache_filename(share_key, "Trips/Tokyo/IMG_0001.jpg"),
            expected_photo_hash,
        )

        expected_vid_hash = (
            hashlib.sha256("192.168.1.99/mediashare::POSTER::videothumb::VR/demo_180_LR.mp4".encode("utf-8")).hexdigest()
            + ".jpg"
        )
        self.assertEqual(
            poster_cache_filename(share_key, "videothumb::VR/demo_180_LR.mp4"),
            expected_vid_hash,
        )
        self.assertEqual(
            remote_artwork_filename(expected_vid_hash, is_encrypted=True),
            expected_vid_hash[:-4] + ".dat",
        )

    def test_qis2_aes256_gcm_envelope_structure_and_roundtrip(self) -> None:
        plaintext = b'{"schemaVersion":2,"test":"\xe5\x8f\xb0\xe5\x8c\x97"}'
        envelope = encrypt_bytes_qis2(plaintext, "2468")
        magic, version = struct.unpack(">IB", envelope[:5])
        self.assertEqual(magic, CRYPTO_MAGIC)
        self.assertEqual(version, CRYPTO_VERSION)
        self.assertGreaterEqual(len(envelope), 5 + 16 + 12 + len(plaintext) + 16)

        self.assertEqual(decrypt_bytes_qis2(envelope, "2468"), plaintext)
        self.assertIsNone(decrypt_bytes_qis2(envelope, "0000"))

    def test_vr_format_spec_and_offline_geocoder_parity(self) -> None:
        self.assertEqual(detect_vr_format("Tokyo_Walk_8K_180_LR.mp4"), "VR180_SBS")
        self.assertEqual(detect_vr_format("Sample_360_TB.mkv"), "VR360_TB")
        self.assertEqual(detect_vr_format("normal_clip.mp4", video_width=7680, video_height=3840), "VR180_SBS")
        self.assertEqual(detect_vr_format("movie_4k.mp4", video_width=3840, video_height=2160), "FLAT_2D")

        res, codec, fps = parse_media_specs("Demo_8K_HEVC_60fps.mp4")
        self.assertEqual((res, codec, fps), ("8K", "HEVC", "60fps"))

        self.assertEqual(resolve_offline_location_name(25.0330, 121.5654), "台北")
        self.assertEqual(resolve_offline_location_name(35.6762, 139.6503), "東京")

    def test_end_to_end_standard_incremental_and_private_encrypted(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg not installed")

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            photos_dir = root / "Photos"
            videos_dir = root / "Videos"
            photos_dir.mkdir()
            videos_dir.mkdir()

            # Generate real 640x480 JPEG photo + real 2-second MP4 video via ffmpeg
            photo_file = photos_dir / "IMG_20250501_100000.jpg"
            video_file = videos_dir / "Demo_Clip_180_LR.mp4"
            nfo_file = videos_dir / "Demo_Clip_180_LR.nfo"
            nfo_file.write_text(
                "<movie><title>測試 VR 影片</title><year>2025</year><genre>VR180</genre></movie>",
                encoding="utf-8",
            )

            subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=640x480", "-frames:v", "1", str(photo_file)],
                check=True,
            )
            subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=24", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video_file)],
                check=True,
            )

            targets = [
                FolderTarget(mount_path=str(root), host="192.0.2.10", share_name="Media", sub_path="Photos", content_type="PHOTO", label="相片"),
                FolderTarget(mount_path=str(root), host="192.0.2.10", share_name="Media", sub_path="Videos", content_type="VIDEO", label="影片"),
            ]

            # 1) First Standard Space run (GZIP enabled, full thumbs)
            indexer = MacLibraryIndexer()
            p1 = indexer.run_blocking(IndexJobConfig(sync_root_mount=str(root), profile="standard", targets=targets, workers=4, use_gzip=True, index_only=False))
            self.assertEqual(p1["state"], "completed")
            self.assertEqual(p1["thumbsGenerated"], 2)
            self.assertEqual(p1["thumbsSkipped"], 0)

            backup_file = root / STANDARD_BACKUP_GZ_REL
            self.assertTrue(backup_file.is_file())
            snap = json.loads(gzip.decompress(backup_file.read_bytes()).decode("utf-8"))
            self.assertEqual(snap["schemaVersion"], 2)
            self.assertEqual(len(snap["mediaItems"]), 2)
            vid_item = next(x for x in snap["mediaItems"] if x["filename"] == "Demo_Clip_180_LR.mp4")
            self.assertEqual(vid_item["displayTitle"], "測試 VR 影片")
            self.assertEqual(vid_item["vrFormatName"], "VR180_SBS")
            self.assertGreater(vid_item["durationMs"], 1500)
            self.assertTrue((root / STANDARD_THUMBS_REL / vid_item["posterFile"]).is_file())

            # Inject custom card + resume progress to verify second run preserves them!
            snap["customCards"] = [{"id": "c1", "title": "精選", "colorHex": 4294933039, "keywordsCsv": "VR", "matchAllKeywords": False, "vrFilterModeName": "ALL", "shareKeyFilter": None, "sortOrder": 0, "createdAtMs": 1}]
            vid_item["lastPositionMs"] = 999
            vid_item["lastPlayedAtMs"] = 1700000000000
            backup_file.write_bytes(gzip.compress(json.dumps(snap).encode("utf-8")))

            # 2) Second Standard Space run -> must skip existing thumbs & keep card + resume!
            p2 = indexer.run_blocking(IndexJobConfig(sync_root_mount=str(root), profile="standard", targets=targets, workers=4, use_gzip=True, index_only=False))
            self.assertEqual(p2["state"], "completed")
            self.assertEqual(p2["thumbsGenerated"], 0)
            self.assertEqual(p2["thumbsSkipped"], 2)
            snap2 = load_existing_backup(str(root), "standard")
            self.assertIsNotNone(snap2)
            self.assertEqual(len(snap2["customCards"]), 1)
            vid_item2 = next(x for x in snap2["mediaItems"] if x["filename"] == "Demo_Clip_180_LR.mp4")
            self.assertEqual(vid_item2["lastPositionMs"], 999)

            # 3) Personal Space AES-256-GCM + GZIP encrypted run with custom sync_sub_path
            p3 = indexer.run_blocking(IndexJobConfig(sync_root_mount=str(root), sync_sub_path="MyPrivateSync", profile="private", targets=targets, pin="4321", workers=4, use_gzip=True, skip_exif_gps=True))
            self.assertEqual(p3["state"], "completed")
            self.assertEqual(p3["thumbsGenerated"], 2)
            enc_file = root / "MyPrivateSync" / PRIVATE_BACKUP_REL
            self.assertTrue(enc_file.is_file())
            decrypted = decrypt_bytes_qis2(enc_file.read_bytes(), "4321")
            self.assertIsNotNone(decrypted)
            self.assertEqual(decrypted[:2], b"\x1f\x8b")  # GZIP compressed inside AES-256-GCM!
            priv_snap = json.loads(gzip.decompress(decrypted).decode("utf-8"))
            self.assertEqual(len(priv_snap["mediaItems"]), 2)
            enc_thumbs = list((root / "MyPrivateSync" / PRIVATE_THUMBS_REL).glob("*.dat"))
            self.assertEqual(len(enc_thumbs), 2)
            dec_thumb = decrypt_bytes_qis2(enc_thumbs[0].read_bytes(), "4321")
            self.assertIsNotNone(dec_thumb)
            self.assertTrue(dec_thumb.startswith(b"\xff\xd8"))  # Valid JPEG header!

            # 4) Main Space index_only mode (Synology @eaDir fast mode) -> 0 thumbs generated, posterFile is None
            p4 = indexer.run_blocking(IndexJobConfig(sync_root_mount=str(root), sync_sub_path="IndexOnlyTest", profile="standard", targets=targets, workers=4, index_only=True, use_gzip=True))
            self.assertEqual(p4["state"], "completed")
            self.assertEqual(p4["thumbsGenerated"], 0)
            snap4 = load_existing_backup(str(root), "standard", sync_sub_path="IndexOnlyTest")
            self.assertIsNotNone(snap4)
            self.assertEqual(len(snap4["mediaItems"]), 2)
            self.assertTrue(all(x["posterFile"] is None for x in snap4["mediaItems"]))

            # 5) Verify sync_manifest.json + skip-write when unchanged + fast delta on add/delete!
            manifest_path = root / "IndexOnlyTest" / STANDARD_MANIFEST_REL
            self.assertTrue(manifest_path.is_file())
            manifest1 = json.loads(manifest_path.read_text(encoding="utf-8"))
            ver1 = manifest1["versionMs"]
            self.assertEqual(manifest1["itemCount"], 2)

            # Re-run with ZERO changes -> versionMs must stay identical (skip write!)
            p5 = indexer.run_blocking(IndexJobConfig(sync_root_mount=str(root), sync_sub_path="IndexOnlyTest", profile="standard", targets=targets, workers=4, index_only=True, use_gzip=True))
            self.assertEqual(p5["state"], "completed")
            manifest2 = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest2["versionMs"], ver1)

            # Add 1 new photo & delete the old photo -> must emit fast delta!
            new_photo = photos_dir / "IMG_20250602_120000.jpg"
            shutil.copy2(photo_file, new_photo)
            photo_file.unlink()
            p6 = indexer.run_blocking(IndexJobConfig(sync_root_mount=str(root), sync_sub_path="IndexOnlyTest", profile="standard", targets=targets, workers=4, index_only=True, use_gzip=True))
            self.assertEqual(p6["state"], "completed")
            manifest3 = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertGreater(manifest3["versionMs"], ver1)
            self.assertEqual(manifest3["deltaBaseVersionMs"], ver1)
            self.assertEqual(manifest3["deltaUpsertCount"], 1)
            self.assertEqual(manifest3["deltaDeleteCount"], 1)
            delta_path = root / "IndexOnlyTest" / STANDARD_DELTA_GZ_REL
            self.assertTrue(delta_path.is_file())
            delta_obj = json.loads(gzip.decompress(delta_path.read_bytes()).decode("utf-8"))
            self.assertEqual(delta_obj["baseVersionMs"], ver1)
            self.assertEqual(delta_obj["targetVersionMs"], manifest3["versionMs"])
            self.assertEqual(len(delta_obj["upsertItems"]), 1)
            self.assertEqual(delta_obj["upsertItems"][0]["filename"], "IMG_20250602_120000.jpg")
            self.assertEqual(len(delta_obj["deletedIds"]), 1)

    def test_synology_dsm7_thumb_and_daily_scheduler(self) -> None:
        import datetime

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # 1) Verify DSM 7 SYNOPHOTO_THUMB_M.jpg detection
            photo_dir = root / "album"
            photo_dir.mkdir()
            img_path = photo_dir / "IMG_9999.jpg"
            img_path.write_bytes(b"\xff\xd8" + b"\x00" * 1024)
            ea_dir = photo_dir / "@eaDir" / "IMG_9999.jpg"
            ea_dir.mkdir(parents=True)
            fake_thumb = b"\xff\xd8\xff\xe0" + b"A" * 1024
            (ea_dir / "SYNOPHOTO_THUMB_M.jpg").write_bytes(fake_thumb)
            found = find_synology_prebuilt_thumb(img_path)
            self.assertEqual(found, fake_thumb)

            # 2) Verify DailyScheduleManager persistence & due-time execution
            store = root / "schedule_config.json"
            indexer = MacLibraryIndexer()
            sched = DailyScheduleManager(indexer, store_path=store)
            job = sched.upsert_job(
                name="主空間每日同步",
                run_time="03:00",
                enabled=True,
                job_config_dict={
                    "syncRootMount": str(root),
                    "syncSubPath": "backup_main",
                    "profile": "standard",
                    "indexOnly": True,
                    "useGzip": True,
                    "targets": [
                        {
                            "mountPath": str(root),
                            "host": "192.0.2.10",
                            "shareName": "Media",
                            "subPath": "album",
                            "contentType": "PHOTO",
                            "label": "相片",
                        }
                    ],
                },
            )
            self.assertTrue(store.is_file())
            # Before 03:00 -> should NOT run
            ran_early = sched.check_due_jobs_once(now=datetime.datetime(2026, 12, 8, 2, 59))
            self.assertEqual(ran_early, [])
            # At 03:05 -> should run ONCE
            ran_due = sched.check_due_jobs_once(now=datetime.datetime(2026, 12, 8, 3, 5))
            self.assertEqual(ran_due, [job["id"]])
            # Later same day 04:00 -> must NOT re-run!
            ran_again = sched.check_due_jobs_once(now=datetime.datetime(2026, 12, 8, 4, 0))
            self.assertEqual(ran_again, [])
            # Reload from disk -> persisted job + lastRunDate intact
            sched2 = DailyScheduleManager(indexer, store_path=store)
            jobs = sched2.list_public_jobs()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["lastRunDate"], "2026-12-08")
            self.assertEqual(jobs[0]["lastRunStatus"], "completed")


if __name__ == "__main__":
    unittest.main()
