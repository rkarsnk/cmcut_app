"""cut4パイプラインの成果物を検証する(cmcut_pipeline.shから呼ばれる)。

使い方: verify.py <segments.txt> <中間ファイルdir> <マスターTS> <結果テキスト>

計測するもの:
  1. 区間ごとの映像長と音声長(atrimした範囲の長さ)の差、連結後のPCMの実長
  2. マスターの映像フレーム数とフレーム間隔の異常(継ぎ目の飛び・重なり)
  3. マスターの映像長と音声長の差、開始位置の差
  4. マスターをフルデコードしたときのエラー件数

終了コード: 0=異常なし / 3=異常あり / それ以外=検証自体の失敗
標準ライブラリのみを使い、計測はffprobe/ffmpegに任せる。
"""

import json
import os
import subprocess
import sys

FRAME = 1001 / 30000
AAC_PRIMING = 1024  # AACエンコーダが先頭に付ける無音サンプル数

# 異常とみなすしきい値(秒)
TOL_SYNC = FRAME / 2  # 区間の映像長と音声長の差
TOL_OFFSET = FRAME  # 開始位置の差
TOL_INTERVAL = 0.001  # フレーム間隔
TOL_LENGTH = 0.050  # マスターの長さの差(AACの末尾は1フレーム=21ms単位に切り上がる)


def ffprobe(path, *args):
    cmd = ["ffprobe", "-v", "error", *args, "-of", "json", path]
    return json.loads(subprocess.run(cmd, check=True, stdout=subprocess.PIPE).stdout)


def packet_span(path, stream):
    """パケットの表示時刻(昇順)と、最終パケットの長さを返す。"""
    data = ffprobe(path, "-select_streams", stream,
                   "-show_entries", "packet=pts_time,duration_time")
    packets = sorted((float(p["pts_time"]), float(p.get("duration_time", 0)))
                     for p in data["packets"] if "pts_time" in p)
    if not packets:
        sys.exit(f"{path}: ストリーム{stream}にパケットがない")
    return [p[0] for p in packets], packets[-1][1]


def bad_intervals(times):
    return [(a, b - a) for a, b in zip(times, times[1:])
            if abs(b - a - FRAME) > TOL_INTERVAL]


def main():
    segments_path, tmp, master, result_path = sys.argv[1:]
    lines = []
    problems = []

    def out(text=""):
        print(text, flush=True)
        lines.append(text)

    def check(ok, label):
        if not ok:
            problems.append(label)
        return "OK" if ok else "異常"

    with open(segments_path) as f:
        segments = [tuple(map(float, line.split())) for line in f if line.strip()]

    out("■ 区間ごとの映像長と音声長")
    total_frames = 0
    total_audio = 0.0
    for i, (start, end) in enumerate(segments, 1):
        times, _ = packet_span(os.path.join(tmp, f"v{i}.ts"), "v:0")
        video = len(times) * FRAME
        audio = end - start - 2 * FRAME
        total_frames += len(times)
        total_audio += audio
        result = check(abs(video - audio) <= TOL_SYNC, f"区間{i}の映像長と音声長の差")
        out(f"  区間{i}: 映像 {video:.6f}秒 ({len(times)}フレーム) / 音声 {audio:.6f}秒"
            f" / 差 {(video - audio) * 1000:+.3f}ms [{result}]")
    pcm = float(ffprobe(os.path.join(tmp, "audio.wav"),
                        "-show_entries", "format=duration")["format"]["duration"])
    result = check(abs(pcm - total_audio) <= TOL_SYNC, "連結後PCMの実長")
    out(f"  連結後PCMの実長: {pcm:.6f}秒 / 範囲長の合計 {total_audio:.6f}秒"
        f" / 差 {(pcm - total_audio) * 1000:+.3f}ms [{result}]")

    video_times, _ = packet_span(master, "v:0")
    out()
    out("■ マスターの映像フレーム")
    result = check(len(video_times) == total_frames, "映像フレーム数")
    out(f"  フレーム数: {len(video_times)} (区間の合計 {total_frames}) [{result}]")
    bad = bad_intervals(video_times)
    result = check(not bad, "フレーム間隔")
    out(f"  フレーム間隔の異常(飛び・重なり): {len(bad)}件 [{result}]")
    for at, gap in bad[:20]:
        out(f"    {at - video_times[0]:.3f}秒: 間隔 {gap * 1000:.3f}ms (正常 {FRAME * 1000:.3f}ms)")

    audio_times, audio_last = packet_span(master, "a:0")
    rate = int(ffprobe(master, "-select_streams", "a:0",
                       "-show_entries", "stream=sample_rate")["streams"][0]["sample_rate"])
    priming = AAC_PRIMING / rate
    video_len = video_times[-1] - video_times[0] + FRAME
    audio_len = audio_times[-1] - audio_times[0] + audio_last
    diff = audio_len - video_len
    offset = audio_times[0] + priming - video_times[0]
    out()
    out("■ マスターの映像長と音声長")
    out(f"  映像 {video_len:.6f}秒 / 音声 {audio_len:.6f}秒 / 差(音声-映像) {diff * 1000:+.3f}ms")
    result = check(abs(diff - priming) <= TOL_LENGTH, "映像長と音声長の差")
    out(f"  プライミングを除いた差: {(diff - priming) * 1000:+.3f}ms [{result}]")
    result = check(abs(offset) <= TOL_OFFSET, "映像と音声の開始位置の差")
    out(f"  開始位置の差(プライミング補正後、音声-映像): {offset * 1000:+.3f}ms [{result}]")
    out(f"  注: 音声にはAACプライミング{AAC_PRIMING}サンプル(={priming * 1000:.3f}ms)が含まれ、"
        "その分長いのは正常。")

    decode = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", master,
         "-map", "0:v:0", "-map", "0:a:0", "-fps_mode", "passthrough", "-f", "null", "-"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    errors = [e for e in decode.stderr.decode(errors="replace").splitlines() if e.strip()]
    result = check(not errors and decode.returncode == 0, "デコードエラー")
    out()
    out("■ マスターのフルデコード")
    out(f"  デコードエラー: {len(errors)}件 (終了コード {decode.returncode}) [{result}]")
    for e in errors[:20]:
        out(f"    {e}")

    out()
    out("判定: " + ("異常あり (" + "、".join(problems) + ")" if problems else "異常なし"))
    with open(result_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 3 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
