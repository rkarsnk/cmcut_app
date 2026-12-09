#!/usr/bin/env bash
# CMカット＋エンコードの固定パイプライン(2026-12-06の試行で確定した「cut4」方式)。
# WebUI(cmcut_web.py)から呼ばれる。細かいフラグは意図的に引数へ出していない。
#
# 使い方:
#   cmcut_pipeline.sh --detect <入力TS> <作業dir>
#       ComskipでCM区間を検出し、保持区間を <作業dir>/segments.txt に書く(検出のみ)。
#   cmcut_pipeline.sh --run <入力TS> <作業dir> <出力ベース名> [--apple]
#       <作業dir>/segments.txt の区間でマスター(.ts/.mp4)を作り、検証する。
#       --apple を付けるとマスターTSからApple 1080p60相当のエンコードも続けて行う。
#   入力TSは/recorded配下、作業dirは/work配下に限る。成果物は/work/outに出す。
#
# 終了コード: 0=正常 / 3=成果物はできたが検証で異常を検出 / それ以外=失敗
#
# 自動化している方針:
#   - CM検出: Comskipの.edlは「CM区間(除去する範囲)」のリストなので、その補集合を
#     保持区間とする。segments.txtは1行に「開始秒 終了秒」(ファイル先頭からの相対秒)。
#   - キーフレームスナップ: 保持区間の開始・終了とも「その境界時刻以上で最も近い
#     映像キーフレーム(ffprobeのpacket flagsにKを含むもの)の時刻」に合わせる。
#     スナップ後に空になる区間(後述の終端2フレームを除くと何も残らないものを含む)は
#     捨てる。境界以降にキーフレームがない場合、終了は最後のキーフレームに合わせ
#     (ファイル末尾の1GOP未満は落ちる)、開始ならその区間を捨てる。
#     手修正された区間にも効くよう--runの冒頭でも行う(スナップ済みの時刻は動かない)。
#   - 映像: 再エンコードせず、区間ごとにストリームコピーで切り出して連結する。
#     先頭Iより前に表示されるBフレーム(前GOP参照)と、終端キーフレームおよびそれを
#     参照するB 2枚は落とす。
#   - 音声: 映像と同一の絶対時刻範囲をPCMで切り出して連結し、1本の連続したAAC 192kとして
#     一度だけエンコードする(区間ごとにAAC化すると継ぎ目でズレや壊れたフレームが出る)。
#   - 多重化: 各映像区間の長さは「映像パケット数 × 1001/30000」で明示する。
#   - 検証(verify.py): 区間ごとの映像長と音声長の差、完成MP4のフレーム数・フレーム間隔の
#     異常、完成MP4の映像長と音声長の差、フルデコード時のエラー件数。
#
# 映像は29.97fps(1080i)の放送TSを前提とする。

set -euo pipefail

APP_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# 環境変数での上書きはコンテナ外での動作確認用。
RECORDED_ROOT=$(realpath -e -- "${CMCUT_RECORDED:-/recorded}")
WORK_ROOT=$(realpath -e -- "${CMCUT_WORK:-/work}")
OUT_DIR=$WORK_ROOT/out
COMSKIP_INI=${CMCUT_COMSKIP_INI:-$APP_DIR/comskip.ini}

log() { printf '[%(%H:%M:%S)T] %s\n' -1 "$*"; }
die() { log "エラー: $*"; exit 1; }
usage() {
  echo "使い方: $0 --detect <入力TS> <作業dir>"
  echo "        $0 --run <入力TS> <作業dir> <出力ベース名> [--apple]"
  exit 64
}

# --- 引数のパス検証(シンボリックリンクと .. を解決した実パスで判定する) ---

set_input() {
  INPUT=$(realpath -e -- "$1") || die "入力ファイルがない: $1"
  [[ $INPUT == "$RECORDED_ROOT"/* && -f $INPUT ]] || die "入力は${RECORDED_ROOT}配下のファイルに限る: $1"
}

set_work() {
  WORK=$(realpath -m -- "$1")
  [[ $WORK == "$WORK_ROOT"/* ]] || die "作業dirは${WORK_ROOT}配下に限る: $1"
  [[ $WORK != "$OUT_DIR" && $WORK != "$OUT_DIR"/* ]] || die "作業dirに出力先は使えない: $1"
  mkdir -p -- "$WORK"
}

set_name() {
  NAME=$1
  [[ -n $NAME && $NAME != */* && $NAME != .* && $NAME != -* && $NAME != *[[:cntrl:]]* ]] \
    || die "出力ベース名が不正: $NAME"
}

# --- 共通処理 ---

probe_format() { # <項目名> <ファイル>
  ffprobe -v error -show_entries "format=$1" -of default=nw=1:nk=1 -- "$2"
}

# 保持区間の一覧($1)をキーフレームへスナップして segments.txt に書く。
snap_segments() {
  local src=$1 base
  base=$(probe_format start_time "$INPUT")
  log "映像キーフレームの一覧を取得中(ファイル全体を読むため時間がかかる)"
  nice -n 10 ffprobe -v error -select_streams v:0 \
    -show_entries packet=pts_time,flags -of csv=p=0 -- "$INPUT" \
    | awk -F, '$2 ~ /K/ && $1 != "N/A" { print $1 }' > "$WORK/keyframes.txt"
  python3 -I - "$src" "$WORK/keyframes.txt" "$base" "$WORK/segments.txt.new" <<'PY' || die "保持区間を確定できなかった"
import bisect
import re
import sys

src, kf_path, base, dst = sys.argv[1:]
base = float(base)
EPS = 0.001  # スナップ済みの時刻を丸め誤差で次のキーフレームへ送らないための許容差
MIN_LEN = 2.5 * 1001 / 30000  # 終端の2フレームを落とすので、これ以下なら空になる

with open(kf_path) as f:
    keyframes = sorted({round(float(line) - base, 6) for line in f})
keyframes = [k for k in keyframes if k >= 0]
if not keyframes:
    sys.exit("映像キーフレームが見つからない")

segments = []
prev_end = 0.0
with open(src, encoding="utf-8") as f:
    for no, line in enumerate(f, 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)", line)
        if not m:
            sys.exit(f"{no}行目が「開始秒 終了秒」の形式でない: {line}")
        start, end = float(m[1]), float(m[2])
        if end <= start:
            sys.exit(f"{no}行目の終了が開始以前になっている: {line}")
        if start < prev_end - EPS:
            sys.exit(f"{no}行目が前の区間と重なっている(時刻順に並べること): {line}")
        prev_end = end

        i = bisect.bisect_left(keyframes, start - EPS)
        j = bisect.bisect_left(keyframes, end - EPS)
        if i == len(keyframes):
            print(f"  破棄: {start:.3f}-{end:.3f} (以降にキーフレームなし)")
            continue
        s, e = keyframes[i], keyframes[min(j, len(keyframes) - 1)]
        if e - s <= MIN_LEN:
            print(f"  破棄: {start:.3f}-{end:.3f} (スナップ後に空)")
            continue
        print(f"  保持: {start:.3f}-{end:.3f} -> {s:.6f}-{e:.6f} ({e - s:.3f}秒)")
        segments.append((s, e))

if not segments:
    sys.exit("保持区間が1つもない")
with open(dst, "w") as f:
    f.writelines(f"{s:.6f} {e:.6f}\n" for s, e in segments)
PY
  mv -- "$WORK/segments.txt.new" "$WORK/segments.txt"
}

# --- --detect ---

detect() {
  local csdir=$WORK/comskip duration rc=0 edl
  rm -rf -- "$csdir" "$WORK/segments.txt"
  mkdir -- "$csdir"

  log "ComskipでCM区間を検出中: ${INPUT##*/}"
  # CMが見つからないだけでも終了コード1になり得るので、1までは.edlの有無で成否を判断する。
  nice -n 10 comskip --ini="$COMSKIP_INI" --output="$csdir" "$INPUT" < /dev/null || rc=$?
  edl=$(find "$csdir" -maxdepth 1 -name '*.edl' -print -quit)
  [[ $rc -le 1 && -n $edl ]] \
    || die "Comskipの検出結果(.edl)を得られなかった(終了コード $rc)。保持区間を手入力すれば実行はできる"

  # CM区間(開始秒 終了秒 0)の補集合を保持区間の候補にする。
  duration=$(probe_format duration "$INPUT")
  sort -n -- "$edl" | awk -v dur="$duration" '
    NF >= 2 && ($3 == "" || $3 == 0) {
      if ($1 > pos) printf "%.6f %.6f\n", pos, $1
      if ($2 > pos) pos = $2
    }
    END { if (dur > pos) printf "%.6f %.6f\n", pos, dur }
  ' > "$WORK/keep_raw.txt"
  if [[ -s $edl ]]; then
    log "検出されたCM区間:"
    sed 's/^/  /' -- "$edl"
  else
    log "CM区間は検出されなかった(全体を保持区間とする)"
  fi

  snap_segments "$WORK/keep_raw.txt"
  log "検出完了"
}

# --- --run ---

run() {
  local apple=$1 suffix s e i n a b d l base join split="" trims="" labels="" packets verify_rc=0
  local -a suffixes=(.ts .mp4)
  [[ $apple == 1 ]] && suffixes+=(_Apple1080p60.mp4)
  [[ -s $WORK/segments.txt ]] || die "segments.txtがない: $WORK"
  mkdir -p -- "$OUT_DIR"
  for suffix in "${suffixes[@]}"; do
    [[ ! -e $OUT_DIR/$NAME$suffix ]] || die "同名の成果物がある。別の出力名を指定すること: $NAME$suffix"
  done

  # 中間ファイルはTMPに置き、成否によらず終了時に消す。成果物も完成してからoutへ移す。
  TMP=$WORK/tmp
  rm -rf -- "$TMP" "$WORK/verify.txt"
  mkdir -- "$TMP"
  trap 'rm -rf -- "$TMP"' EXIT

  log "保持区間をキーフレームにスナップ"
  snap_segments "$WORK/segments.txt"
  n=$(wc -l < "$WORK/segments.txt")
  base=$(probe_format start_time "$INPUT")

  log "step1: 映像を${n}区間に切り出し(ストリームコピー)"
  i=0
  while read -r s e; do
    i=$((i + 1))
    # 終端キーフレームとそれを参照するB 2枚分(6006 = 2フレーム @90kHz)を落とす。
    l=$(awk -v s="$s" -v e="$e" 'BEGIN { printf "%.0f", (e - s) * 90000 - 6006 }')
    # 読み込みは1秒余分に行い、余りはbsfで落とす。
    d=$(awk -v s="$s" -v e="$e" 'BEGIN { printf "%.6f", e - s + 1 }')
    nice -n 10 ffmpeg -nostdin -hide_banner -loglevel error -y -ss "$s" -t "$d" -i "$INPUT" -copyts \
      -map 0:v:0 -c copy -bsf:v "noise=drop='lt(pts\,startpts)+gte(pts\,startpts+$l)'" -f mpegts "$TMP/v$i.ts"

    # 多重化用: 区間の長さをパケット数から明示する。
    # (TSではprogram側とstream側で同じ値が2回出ることがあるため1行目だけ使う)
    packets=$(ffprobe -v error -select_streams v:0 -count_packets \
      -show_entries stream=nb_read_packets -of default=nw=1:nk=1 "$TMP/v$i.ts" | awk 'NR == 1')
    [[ $packets =~ ^[1-9][0-9]*$ ]] || die "区間${i}の映像が空"
    awk -v i="$i" -v p="$packets" \
      'BEGIN { printf "file '\''v%d.ts'\''\nduration %.6f\n", i, p * 1001 / 30000 }' >> "$TMP/list.txt"

    # 音声用: 映像と同一の絶対時刻範囲 [BASE+s, BASE+e-2フレーム)。
    a=$(awk -v b="$base" -v s="$s" 'BEGIN { printf "%.6f", b + s }')
    b=$(awk -v b="$base" -v e="$e" 'BEGIN { printf "%.6f", b + e - 2 * 1001 / 30000 }')
    split+="[s$i]"
    trims+="[s$i]atrim=start=$a:end=$b,asetpts=PTS-STARTPTS[o$i];"
    labels+="[o$i]"
    log "  区間$i: $s - $e (${packets}フレーム)"
  done < "$WORK/segments.txt"

  log "step2: 音声をPCMで連結し、AACへ一度だけエンコード"
  # 1区間だけなら連結は不要(concatフィルタのn=1はffmpegのバージョンにより使えない)。
  join="concat=n=$n:v=0:a=1"
  [[ $n != 1 ]] || join=anull
  # -rf64 auto: 長時間・5.1chでWAVの4GB上限を超えた場合だけRF64にする。
  nice -n 10 ffmpeg -nostdin -hide_banner -loglevel error -stats -y -copyts -i "$INPUT" \
    -filter_complex "[0:a:0]asplit=$n$split;$trims$labels$join[out]" \
    -map "[out]" -c:a pcm_f32le -rf64 auto "$TMP/audio.wav"
  nice -n 10 ffmpeg -nostdin -hide_banner -loglevel error -stats -y -i "$TMP/audio.wav" \
    -c:a aac -b:a 192k "$TMP/audio.m4a"

  log "step3: 多重化"
  nice -n 10 ffmpeg -nostdin -hide_banner -loglevel warning -stats -y \
    -f concat -safe 0 -i "$TMP/list.txt" -i "$TMP/audio.m4a" \
    -map 0:v:0 -map 1:a:0 -c copy -f mpegts "$TMP/master.ts"
  nice -n 10 ffmpeg -nostdin -hide_banner -loglevel warning -stats -y -i "$TMP/master.ts" \
    -map 0:v:0 -map 0:a:0 -c copy -bsf:a aac_adtstoasc -movflags +faststart -f mp4 "$TMP/master.mp4"

  log "検証: 同期・フレーム間隔・デコードエラーを計測中"
  nice -n 10 python3 -I "$APP_DIR/verify.py" "$WORK/segments.txt" "$TMP" "$TMP/master.mp4" \
    "$WORK/verify.txt" || verify_rc=$?
  [[ $verify_rc == 0 || $verify_rc == 3 ]] || die "検証スクリプトが失敗した(終了コード $verify_rc)"

  mv -- "$TMP/master.ts" "$OUT_DIR/$NAME.ts"
  mv -- "$TMP/master.mp4" "$OUT_DIR/$NAME.mp4"
  log "マスター完成: $NAME.ts / $NAME.mp4"

  if [[ $apple == 1 ]]; then
    log "Apple 1080p60相当エンコード"
    nice -n 10 ffmpeg -hide_banner -nostdin -y -i "$OUT_DIR/$NAME.ts" \
      -map 0:v:0 -map 0:a:0 -map 0:a:0 \
      -vf "bwdif=mode=send_frame:parity=auto:deint=all" \
      -c:v libx264 -preset medium -profile:v high -level:v 4.2 -crf 22 -pix_fmt yuv420p \
      -x264-params "vbv-maxrate=62500:vbv-bufsize=78125:keyint=300:min-keyint=30" \
      -fps_mode passthrough \
      -c:a:0 aac -b:a:0 160k -ac:a:0 2 \
      -c:a:1 ac3 -b:a:1 640k -ac:a:1 2 \
      -f mp4 "$TMP/apple.mp4"
    mv -- "$TMP/apple.mp4" "$OUT_DIR/${NAME}_Apple1080p60.mp4"
    log "Appleエンコード完成: ${NAME}_Apple1080p60.mp4"
  fi

  if [[ $verify_rc != 0 ]]; then
    log "完了(検証で異常を検出。検証結果を確認すること)"
    exit 3
  fi
  log "完了"
}

case ${1:-} in
  --detect)
    [[ $# == 3 ]] || usage
    set_input "$2"
    set_work "$3"
    detect
    ;;
  --run)
    [[ $# == 4 || ($# == 5 && $5 == --apple) ]] || usage
    set_input "$2"
    set_work "$3"
    set_name "$4"
    run "$(($# == 5))"
    ;;
  *)
    usage
    ;;
esac
