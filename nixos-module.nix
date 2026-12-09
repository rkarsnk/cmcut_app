# EPGStationで録画したTSのCMカット＋エンコードを行う常駐WebUIコンテナ(cmcut)をデプロイする
# NixOSモジュール。flake.nix から cmcutSrc(このリポジトリの Dockerfile・comskip.ini・app/ を
# 含むストアパス)を受け取って使う。NixOS-Server-config の hosts/nixserv/container/cmcut.nix
# をこのリポジトリへ移したもので、定義の内容は同等。
#
# EPGStationコンテナはupstreamの更新に追従してイメージごと入れ替わるため、そちらにCMカット用の
# ツールやスクリプトを足し込むような改変はしない。代わりに独立したコンテナを用意し、録画
# ディレクトリ(/srvdata/epgstation/recorded)だけを共有する。録画TSはEPGStationが管理する原本
# なので、このコンテナからは読み取り専用(:ro)でマウントし、recordedには絶対に書き込まない。
# 作業ファイル・完成品は/srvdata/cmcut(コンテナ内/work)に置き、完成ファイルは/work/out
# (ホスト側/srvdata/cmcut/out)に出力する。
#
# 使い方: LAN内のブラウザで http://<ホスト>:8890/ を開き、
#   TSを選択 → 「CM区間を検出」 → 保持区間を確認・修正 → 「エンコード実行」 → ダウンロード
# 認証は入れていない。LAN内利用前提なので、ポート8890をLANの外へ公開しないこと。
#
# 処理方針は README.md と app/cmcut_pipeline.sh の冒頭コメントを参照。
#
# イメージは Dockerfile (Debianベース。Comskipのソースビルド + ffmpeg + python3)を起動前の
# systemd oneshotサービス(cmcut-build-image)で podman build する。ビルドコンテキストは
# cmcutSrc(ストアパス)なので、Dockerfile・app/・comskip.ini を変えた版のflakeを取り込んで
# nixos-rebuild switch すると、ユニットの内容が変わり cmcut-build-image と podman-cmcut が
# 再起動される(実行中のジョブは中断されるので注意)。手動で再ビルドする場合:
#   sudo systemctl restart cmcut-build-image.service
# Debian・Comskipを最新に更新したい場合は、先にキャッシュなしでビルドしておく:
#   sudo podman build --pull=always --no-cache -t localhost/cmcut:latest <cmcutSrcのストアパス>
#   sudo systemctl restart podman-cmcut.service
# (ストアパスは systemctl cat cmcut-build-image.service の ExecStart で確認できる)
# WebUI・パイプライン(app/)とcomskip.iniはイメージに含めず、ストアパスから読み取り専用で
# マウントしている。
#
# rootful podmanで動かす(epgstationと同じ側)。入力のrecordedはepgstationコンテナ(rootful)が
# root所有で書き込むファイルであり、rootfulにしておけば権限やsubuidマッピングを気にせず読める。
# 専用ユーザー+rootlessの隔離はない分、ホスト側で書き込めるのは/srvdata/cmcutだけに絞り、
# 特権やデバイスは渡さない。
#
# エンコードは長時間CPUを占有するため、SSHや録画(mirakurun/epgstation)等の他サービスを
# 圧迫しないよう低優先度で動かす:
#   - podmanの--cpu-shares=256(既定1024に対する相対的な降格。CPUが空いていれば全力で使える)
#   - systemdユニット側でNice=10、CPUWeight/IOWeight=25(既定100)に下げる
# 絶対値の上限(--cpus / --memory)は入れていない。

{ cmcutSrc }:

{ config, ... }:

let
  confDir = cmcutSrc;
  imageName = "localhost/cmcut:latest";
in
{
  systemd.tmpfiles.rules = [
    "d /srvdata/cmcut 0755 root root -"
    "d /srvdata/cmcut/out 0755 root root -"
    "d /srvdata/cmcut/jobs 0755 root root -"
  ];

  systemd.services.cmcut-build-image = {
    description = "Comskip・ffmpeg入り cmcut podmanイメージをビルドする";
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      Delegate = true;
      ExecStart = "${config.virtualisation.podman.package}/bin/podman build -f ${confDir}/Dockerfile -t ${imageName} ${confDir}";
    };
  };

  # oci-containersが生成するpodman-cmcut.serviceより先にローカルイメージを作成する。
  # あわせてユニットの設定を上書きし、低優先度で動かす。
  systemd.services."podman-cmcut" = {
    after = [ "cmcut-build-image.service" ];
    requires = [ "cmcut-build-image.service" ];
    serviceConfig = {
      Nice = 10;
      CPUWeight = 25;
      IOWeight = 25;
    };
  };

  virtualisation.oci-containers.containers.cmcut = {
    image = imageName;
    pull = "never";
    autoStart = true;
    cmd = [
      "python3"
      "/app/cmcut_web.py"
    ];
    ports = [ "8890:8890" ];
    volumes = [
      # 録画TSの入力(読み取り専用。recordedには絶対に書き込まない)
      "/srvdata/epgstation/recorded:/recorded:ro"
      # 作業・出力(完成ファイルは/work/outに出す)
      "/srvdata/cmcut:/work"
      # WebUIとパイプライン
      "${confDir}/app:/app:ro"
      # 読み取り専用の/appの中に重ねるため、マウント先としてapp/comskip.ini(中身は
      # プレースホルダ)を置いてある。設定の実体はこちら側。
      "${confDir}/comskip.ini:/app/comskip.ini:ro"
    ];
    environment.TZ = "Asia/Tokyo";
    extraOptions = [ "--cpu-shares=256" ];
  };
}
