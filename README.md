# kuwadoko (cloud版)

桑の木の撮影場所をXに自動投稿するスクリプト。GitHub Actions上で30分毎に動作し、Google Drive APIで指定フォルダを監視する。

## 構成

- `inbox/` フォルダに置かれた画像を Google Drive API で取得
- EXIF の GPS から住所を Google Maps Geocoding API で逆引き
- Google Maps Static API で地図画像を取得
- Tweepy で X に投稿(元画像 + 地図 計最大4枚)
- 成功: Drive上で `done/` に移動
- GPS取得失敗・投稿失敗: `quarantine/` に移動

## セットアップ

### 1. GCP

- 既存プロジェクトで **Google Drive API** を有効化
- サービスアカウント作成済 → JSON鍵をダウンロード済の想定
- inbox/done/quarantine の3フォルダをサービスアカウント (`xxx@<project>.iam.gserviceaccount.com`) に「**編集者**」で共有
- 3フォルダのIDを取得(Drive上でフォルダを開いたURLの `/folders/` 以降)

### 2. GitHub Secrets (Settings → Secrets and variables → Actions)

| Secret名 | 値 |
|---|---|
| `GCP_SA_JSON` | SAのJSON鍵ファイルの中身を**そのままコピペ** |
| `GOOGLE_MAPS_API_KEY` | Maps APIキー |
| `X_API_KEY` | Xアプリの API Key |
| `X_API_KEY_SECRET` | Xアプリの API Key Secret |
| `X_ACCESS_TOKEN` | Xアカウントの Access Token |
| `X_ACCESS_TOKEN_SECRET` | Xアカウントの Access Token Secret |
| `DRIVE_INBOX_FOLDER_ID` | inboxフォルダID |
| `DRIVE_DONE_FOLDER_ID` | doneフォルダID |
| `DRIVE_QUARANTINE_FOLDER_ID` | quarantineフォルダID |

### 3. 動作確認

GitHub Actions → kuwadoko ワークフロー → **Run workflow** (workflow_dispatch) で手動実行。inboxに画像があれば処理が走る。

問題なければ何もせず30分毎のcronで動き続ける。

## 注意

- GitHub Actionsのcronは時間厳守ではない(混雑時は10分以上遅れることあり)
- アップロード途中のファイルを掴まないよう `modifiedTime > 60秒前` のものだけ処理対象
- HEIC対応のため `pillow-heif` + Ubuntuの`libheif1` を使用
