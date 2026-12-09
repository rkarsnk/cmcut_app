# cmcut_app

EPGStation で録画した TS の CM カット＋エンコードを行う、常駐 WebUI アプリです。
ポート **8890** で WebUI を提供します（LAN 内利用前提・認証なし。8890 を LAN の外へ公開しないこと）。

- CM 区間は Comskip で自動検出し、WebUI で保持区間を確認・修正してからエンコードする。
- カット位置はキーフレームにスナップし、映像は MPEG2 のまま再エンコードせずに連結する。
  音声は映像と同一の時刻範囲を PCM で連結し、AAC 192k へ一度だけエンコードする（2026-12-06 の試行で確定した「cut4」方式）。
- これを保存用マスター（.ts/.mp4）とし、映像と音声の同期・継ぎ目・デコードエラーを自動検証する。
- 必要に応じてマスターから Apple 1080p60 相当の視聴用エンコードも作る。
- アニメでは音声と映像の同期（リップシンク）の正確さを、画質・容量より優先する。

使い方: ブラウザで `http://<ホスト>:8890/` を開き、
TS を選択 → 「CM区間を検出」 → 保持区間を確認・修正 → 「エンコード実行」 → ダウンロード。

## 構成ファイル

| パス | 役割 |
| --- | --- |
| `Dockerfile` | 実行用イメージ（Debian ベース。Comskip のソースビルド + ffmpeg + python3）。アプリ本体はイメージに含めず、実行時にマウントする。 |
| `comskip.ini` | Comskip の設定の実体。コンテナ内では `/app/comskip.ini` の上にマウントする。 |
| `app/cmcut_web.py` | WebUI（python3 標準ライブラリのみ）。TS の選択とパイプラインの呼び出し・結果表示を行う薄い画面。ジョブは同時に 1 つまで。 |
| `app/cmcut_pipeline.sh` | CM カット＋エンコードの固定パイプライン（`--detect` で区間検出、`--run` でマスター作成・検証、`--apple` で Apple 1080p60 エンコード）。 |
| `app/verify.py` | パイプラインの成果物を検証する（区間ごとの音声/映像長の差、継ぎ目のフレーム間隔、デコードエラーなど）。 |
| `app/eit_scan.py` | 録画 TS の EIT を読み、現在イベントの切り替わり位置を探す調査用スクリプト。 |
| `app/comskip.ini` | マウントポイント用のプレースホルダ。編集しないこと（`app/` を読み取り専用でマウントするため、マウント先が事前に必要）。 |

## コンテナ内のパス

| コンテナ内 | 内容 |
| --- | --- |
| `/recorded` | 録画 TS の入力（読み取り専用でマウントすること。原本には書き込まない） |
| `/work` | 作業ファイル。完成ファイルは `/work/out`、区間と検証結果は `/work/jobs/<ジョブ>/` |
| `/app` | このリポジトリの `app/`（読み取り専用） |
| `/app/comskip.ini` | このリポジトリの `comskip.ini`（読み取り専用） |

## ビルドと起動

イメージのビルド（podman の例。docker でも同様）:

```sh
podman build -t localhost/cmcut:latest .
# Debian・Comskip を最新に更新したい場合
podman build --pull=always --no-cache -t localhost/cmcut:latest .
```

起動例:

```sh
podman run -d --name cmcut \
  -p 8890:8890 \
  -e TZ=Asia/Tokyo \
  --cpu-shares=256 \
  -v /srvdata/epgstation/recorded:/recorded:ro \
  -v /srvdata/cmcut:/work \
  -v "$PWD/app:/app:ro" \
  -v "$PWD/comskip.ini:/app/comskip.ini:ro" \
  localhost/cmcut:latest python3 /app/cmcut_web.py
```

`app/` と `comskip.ini` はイメージに含めずマウントしているので、これらの変更はコンテナの再起動だけで反映される。
`Dockerfile` を変更したときはイメージの再ビルドが必要。

nixserv 上では NixOS-Server-config の `hosts/nixserv/container/cmcut.nix` が、systemd の oneshot サービス
`cmcut-build-image` でイメージをビルドし、`podman-cmcut` サービスとして上記と同等の構成で起動している
（rootful podman、`--cpu-shares=256`、systemd 側で Nice=10 / CPUWeight・IOWeight=25）。

## 経緯

2026-12-09 に、NixOS-Server-config リポジトリ（ブランチ `oscar/cmcut-encode-container`）の
`hosts/nixserv/container/cmcut/` からアプリ一式をこのリポジトリへ分離した。
ファイル内容は移行元のまま変更していない。デプロイ設定（`cmcut.nix`）は引き続き NixOS-Server-config 側にある。
