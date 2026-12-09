#!/usr/bin/env bash
# CMカット＋エンコードの固定パイプライン(2026-12-06の試行で確定した「cut4」方式)。
# WebUI(cmcut_web.py)から呼ばれる。細かいフラグは意図的に引数へ出していない。
#
# 使い方:
#   cmcut_pipeline.sh --detect <入力TS> <作業dir>
#       ComskipでCM区間を検出し、保持区間を <作業dir>/segments.txt に書く(検出のみ)。
#       続けて各境界の前後のフレーム画像を <作業dir>/frames/ に書き出す(--framesと同じ)。
#   cmcut_pipeline.sh --frames <入力TS> <作業dir>
#       <作業dir>/segments.txt の区間をキーフレームへスナップし、各境界(保持区間の
#       開始・終了=CMへの出入り)の前後のフレーム画像を <作業dir>/frames/ に書き出す。
#       一覧は <作業dir>/frames/frames.json。
#   cmcut_pipeline.sh --tail <入力TS> <作業dir>
#       録画の末尾3分間を2秒間隔でフレーム抽出し、<作業dir>/tail/ に書き出す(末尾フレーム
#       シート。一覧は <作業dir>/tail/tail.json)。--detectの最後にも自動で行う。
#   cmcut_pipeline.sh --run <入力TS> <作業dir> <出力ベース名> [--apple]
#       <作業dir>/segments.txt の区間でマスター(.ts のみ)を作り、検証する。
#       --apple を付けるとマスターTSからApple 1080p60相当のエンコード(_Apple1080p60.mp4)も
#       続けて行う。MP4を作るのはこの場合だけ。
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
#   - 検証(verify.py): 区間ごとの映像長と音声長の差、マスターTSのフレーム数・フレーム間隔の
#     異常、マスターTSの映像長と音声長の差、フルデコード時のエラー件数。
#   - 境界フレーム: 各境界の切断点(保持区間の開始は開始時刻のフレーム、終了は最初に
#     落とすフレーム=終了時刻の2フレーム前)について、-1秒・直前・直後・+1秒の4枚を
#     横320pxのJPEGで書き出す。キーフレーム一覧(keyframes.txt)が作業dirにあれば再利用する。
#   - 末尾フレームシート: 最後の保持区間の内側に残ったCM・番宣は境界に現れないので、
#     末尾3分間(録画が短ければ全体)を2秒間隔・横320pxのJPEGで並べて目で探せるようにする。
#     時刻は偶数秒(ファイル先頭からの相対秒)に揃える。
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
  echo "        $0 --frames <入力TS> <作業dir>"
  echo "        $0 --tail <入力TS> <作業dir>"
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
  if [[ -s $WORK/keyframes.txt ]]; then
    log "映像キーフレームの一覧は取得済みのものを使う"
  else
    log "映像キーフレームの一覧を取得中(ファイル全体を読むため時間がかかる)"
    nice -n 10 ffprobe -v error -select_streams v:0 \
      -show_entries packet=pts_time,flags -of csv=p=0 -- "$INPUT" \
      | awk -F, '$2 ~ /K/ && $1 != "N/A" { print $1 }' > "$WORK/keyframes.txt.new"
    mv -- "$WORK/keyframes.txt.new" "$WORK/keyframes.txt"
  fi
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
  # 境界フレームは確認用なので、失敗しても検出結果は使えるようにする。
  extract_frames || log "警告: 境界フレームを抽出できなかった(「境界フレームを再生成」で再試行できる)"
  extract_tail || log "警告: 末尾フレームを抽出できなかった"
}

# --- 境界フレーム(--detectの後半と--frames) ---

# segments.txt(スナップ済み)の各境界の前後のフレームを frames/ に書き出す。
extract_frames() {
  local dir=$WORK/frames
  rm -rf -- "$dir"
  mkdir -- "$dir"
  log "境界フレームを抽出中(1境界につき4枚)"
  python3 -I - "$INPUT" "$WORK/segments.txt" "$dir" "$(probe_format duration "$INPUT")" <<'PY'
import json
import os
import subprocess
import sys

src, seg_path, out_dir, duration = sys.argv[1:]
duration = float(duration)
FRAME = 1001 / 30000
PRE = 3  # 目的のフレームの何秒手前からデコードするか(放送のGOPは0.5〜1秒程度)
# 1080iの放送TSを横320pxに縮小する(SARを反映して表示上の縦横比に合わせる)。
VF = "yadif=deint=interlaced,scale=320:trunc(320/dar/2)*2,setsar=1"


def clock(t):
    m, sec = divmod(t, 60)
    h, m = divmod(int(m), 60)
    return f"{h}:{m:02d}:{sec:06.3f}" if h else f"{m}:{sec:06.3f}"


with open(seg_path) as f:
    segments = [tuple(map(float, line.split())) for line in f if line.strip()]

# 切断点 = 保持側と除去側が切り替わる最初のフレームの時刻。
# 開始境界: 開始時刻のフレームから保持。終了境界: 終了キーフレームとその直前のB 2枚を落とすので
# 終了時刻の2フレーム前から除去(パイプラインの切り出しと同じ)。
boundaries = []
for i, (start, end) in enumerate(segments, 1):
    boundaries.append({"segment": i, "kind": "start", "cut": start, "keep_after": True})
    boundaries.append({"segment": i, "kind": "end", "cut": end - 2 * FRAME, "keep_after": False})

failed = 0
for n, b in enumerate(boundaries, 1):
    cut = b["cut"]
    shots = [("-1秒", cut - 1, False), ("直前", cut - FRAME, False),
             ("直後", cut, True), ("+1秒", cut + 1, True)]
    b["frames"] = []
    side = "保持" if b["keep_after"] else "除去"
    other = "除去" if b["keep_after"] else "保持"
    print(f"  境界 {n}/{len(boundaries)}: 区間{b['segment']}の"
          f"{'開始' if b['kind'] == 'start' else '終了'} {clock(cut)}", flush=True)
    for k, (label, t, after) in enumerate(shots):
        if t < 0 or t > duration:
            continue
        name = f"s{b['segment']:03d}_{b['kind']}_{k}.jpg"
        # 入力側のシークはDTS基準でキーフレームに飛ぶため、キーフレーム直前に表示される
        # Bフレーム(前GOP参照)が取れない。PRE秒手前からデコードし、出力側の-ssで目的の
        # フレームを選ぶ。表示時刻ちょうどは丸め誤差で1つずれ得るので半フレーム手前を指定する。
        pre = max(t - PRE, 0)
        rel = max(t - FRAME / 2 - pre, 0)
        cmd = ["nice", "-n", "10", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
               "-ss", f"{pre:.6f}", "-i", src, "-ss", f"{rel:.6f}",
               "-map", "0:v:0", "-an", "-sn", "-dn",
               "-frames:v", "1", "-vf", VF, "-q:v", "5", os.path.join(out_dir, name)]
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE)
        if r.returncode != 0 or not os.path.isfile(os.path.join(out_dir, name)):
            failed += 1
            msg = r.stderr.decode(errors="replace").strip().splitlines()
            print(f"    {label} {clock(t)}: 抽出失敗 {msg[-1] if msg else ''}", flush=True)
            continue
        b["frames"].append({"label": label, "time": round(t, 6), "clock": clock(t),
                            "side": side if after else other, "file": name})

with open(os.path.join(out_dir, "frames.json.new"), "w", encoding="utf-8") as f:
    json.dump({"segments": [{"start": s, "end": e} for s, e in segments],
               "boundaries": boundaries}, f, ensure_ascii=False)
os.replace(os.path.join(out_dir, "frames.json.new"), os.path.join(out_dir, "frames.json"))
total = sum(len(b["frames"]) for b in boundaries)
print(f"  {len(boundaries)}境界 / {total}枚を書き出した" + (f"(失敗 {failed}枚)" if failed else ""),
      flush=True)
PY
}

# --- 末尾フレームシート(--detectの最後と--tail) ---

# 録画の末尾3分間を2秒間隔で tail/ に書き出す。区間には依存しない。
extract_tail() {
  local dir=$WORK/tail
  rm -rf -- "$dir"
  mkdir -- "$dir"
  log "末尾フレームを抽出中(末尾3分間を2秒間隔)"
  python3 -I - "$INPUT" "$dir" "$(probe_format duration "$INPUT")" <<'PY'
import json
import math
import os
import re
import subprocess
import sys

src, out_dir, duration = sys.argv[1:]
duration = float(duration)
SPAN = 180  # 末尾の何秒を並べるか
STEP = 2    # 間隔(秒)。時刻はこの倍数に揃える
FRAME = 1001 / 30000
PRE = 3     # 最初の目的時刻の何秒手前からデコードするか(extract_framesと同じ理由)
# 目的時刻 first + STEP*k ごとに、その時刻以降で最初のフレームを選ぶ(境界フレームと同じく、
# 丸め誤差のため半フレーム手前から)。fpsフィルタは区間の最後のフレームを選ぶので使わない。
# 選んだフレームのPTSをkにし、-frame_ptsでファイル名をkにする(途中でフレームが欠けても
# 時刻と画像の対応がずれない)。
# yadifは前後のフレームを参照するので、間引く前にかける。
VF = ("yadif=deint=interlaced,"
      "select='gte(t,{o})*(isnan(prev_selected_t)"
      "+gte(floor((t-{o})/{step}),floor((prev_selected_t-{o})/{step})+1))',"
      "settb=1,setpts='floor((T-{o})/{step})',"
      "scale=320:trunc(320/dar/2)*2,setsar=1")


def clock(t):
    m, sec = divmod(t, 60)
    h, m = divmod(int(m), 60)
    return f"{h}:{m:02d}:{sec:06.3f}" if h else f"{m}:{sec:06.3f}"


first = max(math.ceil((duration - SPAN) / STEP) * STEP, 0)
# 入力側の-ssでseekすると、その位置が時刻0になる(フィルタのtはseek位置からの秒)。
pre = max(first - PRE, 0)
cmd = ["nice", "-n", "10", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
       "-ss", f"{pre:.6f}", "-i", src, "-map", "0:v:0", "-an", "-sn", "-dn",
       "-vf", VF.format(step=STEP, o=f"{first - pre - FRAME / 2:.6f}"),
       "-fps_mode", "passthrough", "-q:v", "5", "-frame_pts", "1",
       os.path.join(out_dir, "t%03d.jpg")]
r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
if r.returncode != 0:
    msg = r.stderr.decode(errors="replace").strip().splitlines()
    sys.exit(f"  ffmpegが失敗した: {msg[-1] if msg else r.returncode}")

frames = []
for name in sorted(n for n in os.listdir(out_dir) if re.fullmatch(r"t[0-9]{3}\.jpg", n)):
    t = first + STEP * int(name[1:4])
    if t > duration:  # 末尾で余分に出たもの
        os.remove(os.path.join(out_dir, name))
        continue
    frames.append({"time": t, "clock": clock(t), "file": name})
if not frames:
    sys.exit("  フレームを1枚も書き出せなかった")

with open(os.path.join(out_dir, "tail.json.new"), "w", encoding="utf-8") as f:
    json.dump({"duration": duration, "start": first, "step": STEP, "frames": frames}, f,
              ensure_ascii=False)
os.replace(os.path.join(out_dir, "tail.json.new"), os.path.join(out_dir, "tail.json"))
print(f"  {clock(first)}〜{clock(frames[-1]['time'])} の{len(frames)}枚を書き出した", flush=True)
PY
}

frames() {
  [[ -s $WORK/segments.txt ]] || die "segments.txtがない: $WORK"
  log "保持区間をキーフレームにスナップ"
  snap_segments "$WORK/segments.txt"
  extract_frames || die "境界フレームを抽出できなかった"
  log "境界フレームの生成完了"
}

# --- --run ---

run() {
  local apple=$1 suffix s e i n a b d l base join split="" trims="" labels="" packets verify_rc=0
  local -a suffixes=(.ts)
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

  log "検証: 同期・フレーム間隔・デコードエラーを計測中"
  nice -n 10 python3 -I "$APP_DIR/verify.py" "$WORK/segments.txt" "$TMP" "$TMP/master.ts" \
    "$WORK/verify.txt" || verify_rc=$?
  [[ $verify_rc == 0 || $verify_rc == 3 ]] || die "検証スクリプトが失敗した(終了コード $verify_rc)"

  mv -- "$TMP/master.ts" "$OUT_DIR/$NAME.ts"
  log "マスター完成: $NAME.ts"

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
  --frames)
    [[ $# == 3 ]] || usage
    set_input "$2"
    set_work "$3"
    frames
    ;;
  --tail)
    [[ $# == 3 ]] || usage
    set_input "$2"
    set_work "$3"
    extract_tail || die "末尾フレームを抽出できなかった"
    log "末尾フレームの生成完了"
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
