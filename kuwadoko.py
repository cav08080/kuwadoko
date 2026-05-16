#!/usr/bin/env python3
"""kuwadoko (cloud版): Google Drive API + GitHub Actionsで動作するバージョン"""

import io
import os
import sys
import json
import tempfile
import requests
import tweepy
from datetime import datetime, timedelta, timezone
from math import radians, sin, cos, sqrt, atan2
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
import pillow_heif

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

pillow_heif.register_heif_opener()

# ----- 設定 (環境変数から) -----
INBOX_FOLDER_ID      = os.environ["DRIVE_INBOX_FOLDER_ID"]
DONE_FOLDER_ID       = os.environ["DRIVE_DONE_FOLDER_ID"]
QUARANTINE_FOLDER_ID = os.environ["DRIVE_QUARANTINE_FOLDER_ID"]
GOOGLE_MAPS_API_KEY  = os.environ["GOOGLE_MAPS_API_KEY"]
SA_JSON              = json.loads(os.environ["GCP_SA_JSON"])

STABILITY_SECONDS  = 60   # Drive上で安定したとみなす経過秒数 (アップロード中の取り込み防止)
CLUSTER_DISTANCE_M = 30
CLUSTER_TIME_SEC   = 600
IMAGE_EXTENSIONS   = (".jpg", ".jpeg", ".heic", ".heif")

creds = service_account.Credentials.from_service_account_info(
    SA_JSON, scopes=["https://www.googleapis.com/auth/drive"]
)
drive = build("drive", "v3", credentials=creds, cache_discovery=False)


def list_inbox():
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STABILITY_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = (f"'{INBOX_FOLDER_ID}' in parents "
         f"and trashed=false "
         f"and modifiedTime < '{cutoff}'")
    files, page_token = [], None
    while True:
        resp = drive.files().list(
            q=q,
            fields="nextPageToken, files(id, name, modifiedTime, mimeType)",
            pageSize=100,
            pageToken=page_token,
        ).execute()
        for f in resp.get("files", []):
            if f["name"].lower().endswith(IMAGE_EXTENSIONS):
                files.append(f)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return files


def download_to_temp(file_id, name):
    suffix = os.path.splitext(name)[1]
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as f:
        request = drive.files().get_media(fileId=file_id)
        downloader = MediaIoBaseDownload(f, request, chunksize=4 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return path


def move_in_drive(file_id, from_parent, to_parent):
    drive.files().update(
        fileId=file_id,
        addParents=to_parent,
        removeParents=from_parent,
        fields="id, parents",
    ).execute()


def get_exif_meta(image_path):
    try:
        img = Image.open(image_path)
        exif = img._getexif()
        if not exif:
            return None, None
        gps_info, dt = {}, None
        for tag_id, value in exif.items():
            tag = TAGS.get(tag_id, tag_id)
            if tag == "GPSInfo":
                for gid, gval in value.items():
                    gps_info[GPSTAGS.get(gid, gid)] = gval
            elif tag == "DateTimeOriginal" and dt is None:
                try:
                    dt = datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
                except Exception:
                    dt = None
        gps = None
        if gps_info and "GPSLatitude" in gps_info and "GPSLongitude" in gps_info:
            def dms_to_decimal(dms, ref):
                d, m, s = float(dms[0]), float(dms[1]), float(dms[2])
                v = d + m / 60 + s / 3600
                return -v if ref in ("S", "W") else v
            try:
                lat = dms_to_decimal(gps_info["GPSLatitude"], gps_info["GPSLatitudeRef"])
                lon = dms_to_decimal(gps_info["GPSLongitude"], gps_info["GPSLongitudeRef"])
                gps = (lat, lon)
            except Exception:
                gps = None
        return gps, dt
    except Exception as e:
        print(f"EXIF取得エラー: {e}")
        return None, None


def haversine_m(lat1, lon1, lat2, lon2):
    R = 6371000.0
    p1, p2 = radians(lat1), radians(lat2)
    dp = radians(lat2 - lat1)
    dl = radians(lon2 - lon1)
    a = sin(dp / 2) ** 2 + cos(p1) * cos(p2) * sin(dl / 2) ** 2
    return 2 * R * atan2(sqrt(a), sqrt(1 - a))


def cluster_items(items):
    n = len(items)
    parent = list(range(n))
    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    for i in range(n):
        for j in range(i + 1, n):
            (lat_i, lon_i), (lat_j, lon_j) = items[i]["gps"], items[j]["gps"]
            if haversine_m(lat_i, lon_i, lat_j, lon_j) > CLUSTER_DISTANCE_M:
                continue
            dt_i, dt_j = items[i]["dt"], items[j]["dt"]
            if dt_i and dt_j and abs((dt_i - dt_j).total_seconds()) > CLUSTER_TIME_SEC:
                continue
            union(i, j)
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def reverse_geocode(lat, lon):
    resp = requests.get(
        "https://maps.googleapis.com/maps/api/geocode/json",
        params={"latlng": f"{lat},{lon}", "key": GOOGLE_MAPS_API_KEY, "language": "ja"},
    ).json()
    if resp["status"] != "OK":
        return None, None
    parts = {}
    for c in resp["results"][0]["address_components"]:
        for t in c["types"]:
            parts[t] = c["long_name"]
    prefecture = parts.get("administrative_area_level_1", "")
    city       = parts.get("locality", "")
    ward       = parts.get("sublocality_level_1", "")
    town       = parts.get("sublocality_level_2", "")
    full_address = f"{prefecture}{city}{ward}{town}"
    landmark = get_nearby_landmark(lat, lon)
    return full_address, landmark


def get_nearby_landmark(lat, lon):
    resp = requests.get(
        "https://maps.googleapis.com/maps/api/place/nearbysearch/json",
        params={"location": f"{lat},{lon}", "radius": 200, "key": GOOGLE_MAPS_API_KEY, "language": "ja"},
    ).json()
    if resp["status"] != "OK" or not resp.get("results"):
        return None
    return resp["results"][0]["name"]


def get_map_image(lat, lon, zoom, label):
    resp = requests.get(
        "https://maps.googleapis.com/maps/api/staticmap",
        params={
            "center": f"{lat},{lon}",
            "zoom": zoom,
            "size": "600x400",
            "markers": f"color:red|{lat},{lon}",
            "key": GOOGLE_MAPS_API_KEY,
            "maptype": "roadmap",
        },
    )
    if resp.status_code != 200:
        return None
    fd, path = tempfile.mkstemp(suffix=f"_map_{label}.png")
    with os.fdopen(fd, "wb") as f:
        f.write(resp.content)
    return path


def get_map_images(lat, lon):
    out = []
    for zoom, label in [(18, "close"), (15, "wide")]:
        p = get_map_image(lat, lon, zoom, label)
        if p:
            out.append(p)
    return out


def post_to_x(image_paths, text):
    auth = tweepy.OAuth1UserHandler(
        os.environ["X_API_KEY"],
        os.environ["X_API_KEY_SECRET"],
        os.environ["X_ACCESS_TOKEN"],
        os.environ["X_ACCESS_TOKEN_SECRET"],
    )
    api = tweepy.API(auth)
    client = tweepy.Client(
        consumer_key=os.environ["X_API_KEY"],
        consumer_secret=os.environ["X_API_KEY_SECRET"],
        access_token=os.environ["X_ACCESS_TOKEN"],
        access_token_secret=os.environ["X_ACCESS_TOKEN_SECRET"],
    )
    media_ids = [api.media_upload(p).media_id for p in image_paths]
    client.create_tweet(text=text, media_ids=media_ids or None)
    print(f"投稿完了: {text!r}")


def build_text(address, landmark):
    lines = [address]
    if landmark:
        lines.append(landmark)
    return "\n".join(lines)


def process_cluster(cluster_files, lat, lon):
    address, landmark = reverse_geocode(lat, lon)
    if not address:
        print("住所取得失敗")
        return False
    print(f"住所: {address}, ランドマーク: {landmark}")
    map_paths = get_map_images(lat, lon)
    try:
        post_images = [f["local_path"] for f in cluster_files[:2]] + map_paths
        post_to_x(post_images[:4], build_text(address, landmark))
    except Exception as e:
        print(f"X投稿エラー: {e}")
        return False
    finally:
        for p in map_paths:
            try: os.unlink(p)
            except Exception: pass
    for f in cluster_files:
        move_in_drive(f["id"], INBOX_FOLDER_ID, DONE_FOLDER_ID)
        print(f"移動: {f['name']} → done/")
    return True


def quarantine(file_id, name):
    try:
        move_in_drive(file_id, INBOX_FOLDER_ID, QUARANTINE_FOLDER_ID)
        print(f"隔離: {name} → quarantine/")
    except Exception as e:
        print(f"隔離失敗 ({name}): {e}")


def main():
    print(f"[{datetime.now().isoformat(timespec='seconds')}] kuwadoko cloud 起動")
    files = list_inbox()
    if not files:
        print("inbox空。終了。")
        return
    print(f"対象: {[f['name'] for f in files]}")

    enriched, no_gps_files = [], []
    for f in files:
        try:
            path = download_to_temp(f["id"], f["name"])
        except Exception as e:
            print(f"ダウンロード失敗 ({f['name']}): {e}")
            continue
        gps, dt = get_exif_meta(path)
        if gps is None:
            print(f"GPS情報なし: {f['name']}")
            no_gps_files.append(f)
            try: os.unlink(path)
            except Exception: pass
            continue
        enriched.append({"id": f["id"], "name": f["name"], "gps": gps, "dt": dt, "local_path": path})

    for f in no_gps_files:
        quarantine(f["id"], f["name"])

    if not enriched:
        print("処理完了")
        return

    groups = cluster_items(enriched)
    print(f"{len(groups)}クラスタ: " + ", ".join(
        "[" + ",".join(enriched[i]["name"] for i in g) + "]" for g in groups
    ))

    for g in groups:
        cluster = [enriched[i] for i in g]
        center_lat = sum(c["gps"][0] for c in cluster) / len(cluster)
        center_lon = sum(c["gps"][1] for c in cluster) / len(cluster)
        try:
            ok = process_cluster(cluster, center_lat, center_lon)
        except Exception as e:
            print(f"クラスタ処理で例外: {e}")
            ok = False
        if not ok:
            for c in cluster:
                quarantine(c["id"], c["name"])
        for c in cluster:
            try: os.unlink(c["local_path"])
            except Exception: pass

    print("処理完了")


if __name__ == "__main__":
    main()
