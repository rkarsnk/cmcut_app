# cmcut_app

EPGStation で録画した TS の CM カット＋エンコードを行う、常駐 WebUI アプリです。
ポート **8890** で WebUI を提供します（LAN 内利用前提・認証なし。8890 を LAN の外へ公開しないこと）。

- CM 区間は Comskip で自動検出し、WebUI で保持区間を確認・修正してからエンコードする。
- カット位置はキーフレームにスナップし、映像は MPEG2 のまま再エンコードせずに連結する。
  音声は映像と同一の時刻範囲を PCM で連結し、AAC 192k へ一度だけエンコードする（2026-12-06 の試行で確定した「cut4」方式）。
- これを保存用マスター（.ts）とし、映像と音声の同期・継ぎ目・デコードエラーを自動検証する。
- 必要に応じてマスターから Apple 1080p60 相当の視聴用エンコード（.mp4）も作る。
- CM 区間の検出後、各境界（CM への出入り）の前後のフレーム画像を WebUI に並べ、検出が正しいかを目で確認できる。
- 録画の末尾 3 分間のフレームも並べ、最後の保持区間の内側に残った CM・番宣を見つけて「終了位置」で切り落とせる。
- アニメでは音声と映像の同期（リップシンク）の正確さを、画質・容量より優先する。

使い方: ブラウザで `http://<ホスト>:8890/` を開き、
TS を選択 → 「CM区間を検出」 → 保持区間と境界フレーム・末尾フレームを確認・修正（必要なら終了位置を指定） →
「エンコード実行」 → ダウンロード。

## 成果物

「3. 成果物」の選択で、`/work/out` にできるファイルが変わる。

| 選択 | 成果物 |
| --- | --- |
| マスター作成 | `<出力名>.ts`（マスター TS のみ。MP4 は作らない） |
| マスター＋Apple 1080p60エンコード | `<出力名>.ts` と `<出力名>_Apple1080p60.mp4` |

MP4 を作るのは Apple エンコードを選んだときだけ。以前の版はマスター作成でも MPEG2 のままの `<出力名>.mp4`
を作っていたが、これは廃止した（既に `/work/out` にあるものはそのまま残る）。検証（`verify.py`）はマスター TS に対して行う。

## 境界フレームの確認

「2. 保持区間」の下に、保持区間ごとの開始境界（CM→本編）と終了境界（本編→CM）のフレームを並べる。

- 1 つの境界につき、切断点の -1 秒・直前・直後・+1 秒の 4 枚（横 320px の JPEG）を時刻ラベル付きで表示する。
  緑枠は成果物に残るフレーム、灰色の点線枠は除去されるフレーム。
- 切断点は実際の切り出しと同じ位置にしている。開始境界は（キーフレームへ合わせた）開始時刻のフレームから残し、
  終了境界は終了キーフレームとその直前の B 2 枚を落とすので、終了時刻の 2 フレーム前から除去される。
  時刻はファイル先頭からの位置。
- 「CM区間を検出」の完了時に自動で生成する（検出ジョブの後半。進捗はログに出る）。
- 保持区間を手で書き換えた後は「現在の区間で境界フレームを再生成」で、テキストエリアの区間（キーフレームへ
  合わせた後）について作り直せる。これも 1 つのジョブとして実行され、他のジョブとは同時に動かない。
  同じ録画のキーフレーム一覧を取得済みなら再利用するので、ファイル全体の読み直しは起きない。
- 画像は `/work/jobs/<ジョブ>/frames/` に置かれ、WebUI の `/frames/<ジョブ>/<画像名>` から配信される。
  パイプラインを直接使う場合は `cmcut_pipeline.sh --frames <入力TS> <作業dir>`（`<作業dir>/segments.txt` を使う）。

## 末尾フレームの確認と「終了位置」の指定

末尾の CM や番宣が最後の保持区間の**内側**に残ることがある（Comskip が CM と判定しなかった場合。第 50 話の事例）。
これは検出された境界には現れないので、境界フレームだけでは見つけられない。そのための半手動の仕組み。

### 末尾フレーム

- 「CM区間を検出」の最後に、録画の末尾 3 分間（録画が 3 分未満なら全体）を 2 秒間隔でフレーム抽出し
  （横 320px の JPEG・約 90 枚）、「2. 保持区間」の「末尾フレーム」に時刻ラベル付きで並べる。
- 時刻はファイル先頭からの位置で、偶数秒に揃えている。各時刻について、その時刻以降で最初のフレームを選ぶ
  （境界フレームと同じ基準）。
- 緑枠は現在の最後の区間の終わり（終了位置を指定していればその位置）より前、灰色の点線枠は後ろのフレーム。
  キーフレームへ合わせる前の時刻での色分けなので目安。
- 画像をクリックすると、その時刻が「終了位置」に入る。
- 区間に依存しないので「境界フレームを再生成」では作り直さない。画像は `/work/jobs/<検出ジョブ>/tail/` に置かれ、
  WebUI の `/tail/<ジョブ>/<画像名>` から配信される。パイプラインを直接使う場合は
  `cmcut_pipeline.sh --tail <入力TS> <作業dir>`（一覧は `<作業dir>/tail/tail.json`）。
- 表示はブラウザ上で検出ジョブの結果として保持している。ページを開き直したときに直近のジョブが検出以外
  （境界フレームの再生成やエンコード）だと表示されないので、その場合は検出し直す。

### 終了位置

- 「2. 保持区間」の「終了位置」に、秒数（`1745.5`）または `分:秒`（`29:05`）・`時:分:秒`（`0:29:05.5`）で
  指定する（全角数字も可）。空なら従来どおり区間の欄のまま。
- 指定すると、エンコード実行時に**最後の保持区間の終わり**をこの位置に置き換えてからパイプラインに渡す。
  境界フレームの再生成にも同じく適用されるので、再生成して切れ目を確認できる。適用したことはジョブのログの先頭に出る。
- 保持区間を手で書き換えた場合も、書き換えた後の欄の最後の区間（コメント・空行を除いた最後の行）に適用される。
- 最後の区間の開始以前の値、録画の長さを超える値、形式が不正な値はエラーとし、ジョブを開始しない。
  最後の区間より後ろへ延ばす指定も（録画の長さ以内なら）受け付ける。
- 終了は他の区間と同じく、その時刻以降で最も近いキーフレームに合わせる（最大で 1 GOP、0.5 秒程度後ろへずれる）。
  CM が始まる時刻より少し手前を指定し、境界フレームを再生成して最後の区間の終了境界を確認するとよい。

## 構成ファイル

| パス | 役割 |
| --- | --- |
| `Dockerfile` | 実行用イメージ（Debian ベース。Comskip のソースビルド + ffmpeg + python3）。アプリ本体はイメージに含めず、実行時にマウントする。 |
| `comskip.ini` | Comskip の設定の実体。コンテナ内では `/app/comskip.ini` の上にマウントする。 |
| `app/cmcut_web.py` | WebUI（python3 標準ライブラリのみ）。TS の選択とパイプラインの呼び出し・結果表示を行う薄い画面。ジョブは同時に 1 つまで。 |
| `app/cmcut_pipeline.sh` | CM カット＋エンコードの固定パイプライン（`--detect` で区間検出と境界フレーム・末尾フレーム生成、`--frames` で境界フレームの再生成、`--tail` で末尾フレームの生成、`--run` でマスター TS 作成・検証、`--apple` で Apple 1080p60 エンコード）。 |
| `app/verify.py` | パイプラインの成果物を検証する（区間ごとの音声/映像長の差、継ぎ目のフレーム間隔、デコードエラーなど）。 |
| `app/eit_scan.py` | 録画 TS の EIT を読み、現在イベントの切り替わり位置を探す調査用スクリプト。 |
| `app/comskip.ini` | マウントポイント用のプレースホルダ。編集しないこと（`app/` を読み取り専用でマウントするため、マウント先が事前に必要）。 |

## コンテナ内のパス

| コンテナ内 | 内容 |
| --- | --- |
| `/recorded` | 録画 TS の入力（読み取り専用でマウントすること。原本には書き込まない） |
| `/work` | 作業ファイル。完成ファイルは `/work/out`、区間・境界フレーム・末尾フレーム・検証結果は `/work/jobs/<ジョブ>/` |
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

## flake として使う（NixOS モジュール）

このリポジトリは flake になっており、上記の `cmcut.nix` と同等の NixOS モジュールを公開している。

| 出力 | 内容 |
| --- | --- |
| `nixosModules.cmcut`（`nixosModules.default` も同じ） | cmcut コンテナ一式（`virtualisation.oci-containers.containers.cmcut`、イメージビルド用 oneshot `cmcut-build-image`、`/srvdata/cmcut` の tmpfiles、ポート 8890、低優先度設定） |
| `packages.<system>.cmcut-app` | コンテナに必要なソース（`Dockerfile`・`comskip.ini`・`app/`）だけを入れたストアパス |

モジュールは `Dockerfile`・`app/`・`comskip.ini` をこの flake 自身のソースツリー（ストアパス）から参照するので、
利用側のリポジトリにアプリのファイルを置く必要はない。イメージは従来どおり Debian ベースの `Dockerfile` を
`podman build` してビルドする。モジュールを import するとそのまま有効になる（enable オプションはない）。

NixOS-Server-config 側での組み込み例（`flake.nix`）:

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";
    cmcut.url = "github:rkarsnk/cmcut_app";
    cmcut.inputs.nixpkgs.follows = "nixpkgs";
  };
}
```

ホストの構成で（`cmcut.nix` の import の代わりに）モジュールを import する:

```nix
{ inputs, ... }:
{
  imports = [ inputs.cmcut.nixosModules.cmcut ];
}
```

更新の反映:

- `nix flake update cmcut` で新しいリビジョンを取り込み `nixos-rebuild switch` すると、`Dockerfile`・`app/`・`comskip.ini`
  のどれかが変わっていればストアパスが変わるため、`cmcut-build-image`（イメージの再ビルド）と `podman-cmcut` が再起動される
  （実行中のジョブは中断されるので注意）。README など他のファイルだけの変更では再起動されない。
- Debian・Comskip を最新に更新したい場合は、キャッシュなしでビルドしてからコンテナを再起動する。ビルドコンテキストの
  ストアパスは `systemctl cat cmcut-build-image.service` の `ExecStart` で確認できる:

  ```sh
  sudo podman build --pull=always --no-cache -t localhost/cmcut:latest /nix/store/<hash>-cmcut-app-src
  sudo systemctl restart podman-cmcut.service
  ```

## 経緯

2026-12-09 に、NixOS-Server-config リポジトリ（ブランチ `oscar/cmcut-encode-container`）の
`hosts/nixserv/container/cmcut/` からアプリ一式をこのリポジトリへ分離した。
ファイル内容は移行元のまま変更していない。デプロイ設定（`cmcut.nix`）は引き続き NixOS-Server-config 側にある。
