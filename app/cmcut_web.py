"""cmcutのWebUI(python3標準ライブラリのみ)。

LAN内利用前提。認証なしなので公開範囲はホストのLANに限ること。

/recordedのTSを選び、cmcut_pipeline.shを呼び出して結果を見せるだけの薄い画面で、
処理の中身(cut4方式)はすべてパイプライン側にある。同時に動かせるジョブは検出・
エンコード・境界フレーム生成を合わせて1つだけ。ジョブの状態はメモリ上にのみ持ち、再起動で
消える(完成ファイルは/work/out、区間・境界フレーム・末尾フレーム・検証結果は/work/jobs/<ジョブ>/に残る)。
成果物は「マスター作成」ならマスターTSのみ、「マスター＋Apple」ならそれに加えてApple
1080p60エンコードのMP4。
「終了位置」が指定されていれば、エンコードと境界フレームの再生成の前に、保持区間の最後の
区間の終わりをその位置に置き換えてからパイプラインに渡す。

起動: python3 /app/cmcut_web.py
"""

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import unicodedata
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

PORT = 8890
# 環境変数での上書きはコンテナ外での動作確認用(パイプラインと共通)。
RECORDED = os.environ.get("CMCUT_RECORDED", "/recorded")
WORK = os.environ.get("CMCUT_WORK", "/work")
OUT = os.path.join(WORK, "out")
JOBS = os.path.join(WORK, "jobs")
PIPELINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cmcut_pipeline.sh")
MAX_BODY = 1024 * 1024
LOG_LINES = 200
JOB_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{9}")
FRAME_FILE = re.compile(r"s[0-9]{3}_(start|end)_[0-3]\.jpg")
TAIL_FILE = re.compile(r"t[0-9]{3}\.jpg")
# パイプライン(snap_segments)と同じ「開始秒 終了秒」の形式。
SEGMENT_LINE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)")
NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")


class UserError(Exception):
    """利用者にそのまま見せるエラー。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def list_recorded():
    """/recorded配下のTS(サブディレクトリ含む)を新しい順に返す。"""
    files = []
    for root, _, names in os.walk(RECORDED):
        for name in names:
            path = os.path.join(root, name)
            if name.lower().endswith((".ts", ".m2ts")) and os.path.isfile(path):
                st = os.stat(path)
                files.append({"name": os.path.relpath(path, RECORDED),
                              "size": st.st_size, "mtime": st.st_mtime})
    return sorted(files, key=lambda f: f["mtime"], reverse=True)


def list_outputs():
    files = []
    if os.path.isdir(OUT):
        for entry in os.scandir(OUT):
            if entry.is_file(follow_symlinks=False) and not entry.name.startswith("."):
                st = entry.stat()
                files.append({"name": entry.name, "size": st.st_size, "mtime": st.st_mtime})
    return sorted(files, key=lambda f: f["mtime"], reverse=True)


def sanitize_name(name):
    """拡張子なしの出力名を、ファイル名として安全な形にする。"""
    name = name.encode("utf-8", "replace").decode("utf-8")
    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", name).strip().lstrip(".-").strip()
    # 接尾辞(_Apple1080p60.mp4)を足してもファイル名の上限255バイトに収める。
    return name.encode("utf-8")[:200].decode("utf-8", "ignore") or "cmcut"


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read_frames(job_dir):
    """パイプラインが書いた境界フレームの一覧(frames/frames.json)。なければNone。"""
    return read_json(os.path.join(job_dir, "frames", "frames.json"))


def read_tail(job_dir):
    """パイプラインが書いた末尾フレームの一覧(tail/tail.json)。なければNone。"""
    return read_json(os.path.join(job_dir, "tail", "tail.json"))


def clock(t):
    m, sec = divmod(t, 60)
    h, m = divmod(int(m), 60)
    return f"{h}:{m:02d}:{sec:06.3f}" if h else f"{m}:{sec:06.3f}"


def parse_position(text):
    """終了位置の入力(秒数、分:秒、時:分:秒。全角も可)を秒にする。空ならNone。"""
    text = unicodedata.normalize("NFKC", text).strip()
    if not text:
        return None
    parts = text.split(":")
    if (len(parts) > 3 or not NUMBER.fullmatch(parts[-1])
            or not all(p.isascii() and p.isdigit() for p in parts[:-1])):
        raise UserError(f"終了位置は秒数か「分:秒」「時:分:秒」で指定してください: {text}")
    sec = float(parts[-1])
    nums = [int(p) for p in parts[:-1]]
    if (len(parts) > 1 and sec >= 60) or (len(parts) == 3 and nums[1] >= 60):
        raise UserError(f"終了位置の分・秒は60未満で指定してください: {text}")
    total = 0
    for n in nums:
        total = total * 60 + n
    return total * 60 + sec


def apply_end(segments, end):
    """保持区間のテキストのうち最後の区間の終わりをend(秒)に置き換えたテキストを返す。

    最後の区間とは、コメントと空行を除いた最後の行(パイプラインは時刻順を要求する)。
    endが最後の区間の開始以前ならUserError。戻り値は(新しいテキスト, 開始, 元の終了)。
    """
    lines = segments.replace("\r\n", "\n").split("\n")
    for i in range(len(lines) - 1, -1, -1):
        body = lines[i].split("#", 1)[0].strip()
        if body:
            break
    else:
        raise UserError("保持区間が空です")
    m = SEGMENT_LINE.fullmatch(body)
    if not m:
        raise UserError(f"最後の区間が「開始秒 終了秒」の形式ではありません: {body}")
    start, old_end = float(m[1]), float(m[2])
    if end <= start:
        raise UserError(f"終了位置 {clock(end)}（{end:g}秒）が最後の区間の開始 "
                        f"{clock(start)}（{start:g}秒）以前です")
    lines[i] = f"{m[1]} {end:.6f}"
    return "\n".join(lines), start, old_end


def probe_duration(source):
    """録画の長さ(秒)。パイプラインと同じくffprobeのformat=durationを使う。"""
    try:
        r = subprocess.run(["nice", "-n", "10", "ffprobe", "-v", "error", "-show_entries",
                            "format=duration", "-of", "default=nw=1:nk=1",
                            "--", os.path.join(RECORDED, source)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        return float(r.stdout.decode().strip().splitlines()[0])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        raise UserError("録画の長さを取得できないため、終了位置を確認できません", 500) from None


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


class Job:
    """パイプラインの1回の実行。"""

    def __init__(self, kind, source, segments=None, name=None, apple=False, keyframes=None,
                 requested=None, requested_end="", end_note=None):
        self.id = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}"
        self.kind = kind
        self.input = source
        self.name = name
        # 依頼された区間と終了位置(UIで、生成後に編集されたかの判定に使う)。
        # segmentsは終了位置を適用した後のもので、これをパイプラインに渡す。
        self.requested = segments if requested is None else requested
        self.requested_end = requested_end
        self.status = "running"
        self.dir = os.path.join(JOBS, self.id)
        self.log = deque(maxlen=LOG_LINES)
        self.log_lock = threading.Lock()
        os.makedirs(self.dir)
        if end_note:
            self._append(end_note.encode(), False)

        self.source_stat = source_stat(source)
        command = ["bash", PIPELINE, f"--{kind}", os.path.join(RECORDED, source), self.dir]
        if kind in ("run", "frames"):
            with open(os.path.join(self.dir, "segments.txt"), "w", encoding="utf-8") as f:
                f.write(segments.replace("\r\n", "\n").rstrip("\n") + "\n")
        if keyframes:
            # 同じ録画で取得済みのキーフレーム一覧を再利用し、ファイル全体の読み直しを省く。
            shutil.copyfile(keyframes, os.path.join(self.dir, "keyframes.txt"))
        if kind == "run":
            command.append(name)
            if apple:
                command.append("--apple")
        # 停止時にffmpeg等の子プロセスごと止められるよう、独立したプロセスグループにする。
        self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self):
        try:
            self._read_log()
        finally:
            code = self.process.wait()
            self.status = {0: "done", 3: "warning"}.get(code, "failed")
            path = os.path.join(self.dir, "keyframes.txt")
            if self.status != "failed" and os.path.isfile(path):
                keyframe_cache[self.input] = (path, self.source_stat)

    def _read_log(self):
        # ffmpegの進捗は\rで同じ行を書き換えるので、\rで終わった行は次の行で置き換える。
        pending = b""
        replace = False
        while chunk := self.process.stdout.read1(65536):
            *parts, pending = re.split(rb"(\r\n|\r|\n)", pending + chunk)
            for text, end in zip(parts[::2], parts[1::2]):
                if not text:
                    replace = replace and end == b"\r"
                    continue
                self._append(text, replace)
                replace = end == b"\r"
        if pending:
            self._append(pending, replace)

    def _append(self, text, replace):
        with self.log_lock:
            if replace and self.log:
                self.log.pop()
            self.log.append(text.decode("utf-8", "replace"))

    def state(self):
        status = self.status
        with self.log_lock:
            log = "\n".join(self.log)
        finished = status != "running"
        return {
            "id": self.id, "kind": self.kind, "input": self.input, "name": self.name,
            "status": status, "log": log,
            "segments": read_text(os.path.join(self.dir, "segments.txt")) if finished else "",
            "verify": read_text(os.path.join(self.dir, "verify.txt")) if finished else "",
            "frames": read_frames(self.dir) if finished and self.kind != "run" else None,
            "tail": read_tail(self.dir) if finished and self.kind == "detect" else None,
            "requested": self.requested,
            "requested_end": self.requested_end,
        }


def source_stat(source):
    st = os.stat(os.path.join(RECORDED, source))
    return st.st_size, st.st_mtime_ns


current_job = None
job_lock = threading.Lock()
# 入力ファイル名 -> (keyframes.txtのパス, 取得時の入力のサイズと更新時刻)。
keyframe_cache = {}


def start_job(kind, body):
    global current_job

    def text(key):
        value = body.get(key, "")
        if not isinstance(value, str):
            raise UserError(f"{key}の形式が不正です")
        return value

    source = text("input")
    # 一覧にある名前だけを受け付ける(パストラバーサル防止)。
    if source not in {f["name"] for f in list_recorded()}:
        raise UserError("入力ファイルを一覧から選んでください")
    options = {}
    if kind in ("run", "frames"):
        options["segments"] = text("segments").encode("utf-8", "replace").decode("utf-8")
        if not options["segments"].strip():
            raise UserError("保持区間が空です。先にCM区間を検出するか、区間を入力してください")
        # 終了位置: 最後の保持区間の終わりを置き換える(区間を手で書き換えていても同じ)。
        end_text = text("end")  # UIでの比較用にそのまま返す
        end = parse_position(end_text)
        if end is not None:
            duration = probe_duration(source)
            if end > duration:
                raise UserError(f"終了位置 {clock(end)}（{end:g}秒）が録画の長さ "
                                f"{clock(duration)}（{duration:.3f}秒）を超えています")
            options["requested"] = options["segments"]
            options["segments"], start, old_end = apply_end(options["segments"], end)
            options["end_note"] = (f"終了位置の指定: 最後の区間 {start:g}-{old_end:g} の終わりを "
                                   f"{end:.6f}（{clock(end)}）に置き換えた")
        options["requested_end"] = end_text
    if kind == "frames":
        cached = keyframe_cache.get(source)
        if cached and os.path.isfile(cached[0]) and cached[1] == source_stat(source):
            options["keyframes"] = cached[0]
    if kind == "run":
        if text("mode") not in ("master", "apple"):
            raise UserError("成果物の指定が不正です")
        options["apple"] = text("mode") == "apple"
        default = os.path.splitext(os.path.basename(source))[0]
        options["name"] = sanitize_name(text("name").strip() or default)
    with job_lock:
        if current_job and current_job.status == "running":
            raise UserError("別のジョブが実行中です", 409)
        current_job = Job(kind, source, **options)
        return current_job.state()


class Handler(BaseHTTPRequestHandler):
    timeout = 60

    def _send(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, value, status=200):
        self._send(status, "application/json; charset=utf-8", json.dumps(value).encode())

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
        elif path == "/api/files":
            self._json({"recorded": list_recorded(), "outputs": list_outputs()})
        elif path == "/api/job":
            job = current_job
            self._json(job.state() if job else None)
        elif path.startswith("/download/"):
            self._download(unquote(path[len("/download/"):]))
        elif path.startswith("/frames/"):
            self._frame(path[len("/frames/"):], "frames", FRAME_FILE)
        elif path.startswith("/tail/"):
            self._frame(path[len("/tail/"):], "tail", TAIL_FILE)
        else:
            self._json({"error": "見つかりません"}, 404)

    def _download(self, name):
        # /work/out直下に実在する通常ファイルの名前だけを受け付ける(パストラバーサル防止)。
        if name not in {f["name"] for f in list_outputs()}:
            self._json({"error": "ファイルがありません"}, 404)
            return
        with open(os.path.join(OUT, name), "rb") as f:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Content-Disposition",
                             "attachment; filename*=UTF-8''" + quote(name, safe="", errors="replace"))
            self.end_headers()
            try:
                shutil.copyfileobj(f, self.wfile, 1024 * 1024)
            except OSError:
                self.close_connection = True  # ダウンロードの中断

    def _frame(self, rest, subdir, pattern):
        # /frames/<ジョブID>/<画像名>(境界フレーム)と/tail/<ジョブID>/<画像名>(末尾フレーム)。
        # どちらも決まった形式の名前だけを受け付ける。
        job_id, _, name = rest.partition("/")
        path = os.path.join(JOBS, job_id, subdir, name)
        if not (JOB_ID.fullmatch(job_id) and pattern.fullmatch(name)
                and os.path.isfile(path) and not os.path.islink(path)):
            self._json({"error": "画像がありません"}, 404)
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        # 同じジョブの画像は作り直さない(再生成は別ジョブ)のでキャッシュしてよい。
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        kind = {"/api/detect": "detect", "/api/run": "run", "/api/frames": "frames"}.get(self.path)
        try:
            if not kind:
                raise UserError("見つかりません", 404)
            # 認証がないので、せめて他サイトのページからのジョブ起動は拒否する。
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                raise UserError("別のサイトからの操作は受け付けません", 403)
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 <= length <= MAX_BODY:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                raise UserError("リクエストの形式が不正です") from None
            self._json(start_job(kind, body))
        except UserError as e:
            self._json({"error": str(e)}, e.status)
        except OSError as e:
            self._json({"error": f"ジョブを開始できません: {e}"}, 500)

    def log_message(self, format, *args):
        # 状態のポーリングでjournalが埋まらないようにする。
        # (リクエスト行を読む前のタイムアウト等ではself.pathがない)
        if getattr(self, "path", "") != "/api/job":
            super().log_message(format, *args)


PAGE = r"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>cmcut</title>
<style>
:root { color-scheme: light dark; }
body { font-family: sans-serif; max-width: 60rem; margin: 1rem auto; padding: 0 1rem; line-height: 1.6; }
h2 { font-size: 1.1rem; margin: 1.5rem 0 .5rem; }
label { display: block; overflow-wrap: anywhere; }
#recorded { max-height: 18rem; overflow-y: auto; border: 1px solid #8888; padding: .5rem; }
textarea, input[type=text] { width: 100%; box-sizing: border-box; font: inherit; }
textarea { font-family: monospace; }
pre { border: 1px solid #8888; padding: .5rem; max-height: 22rem; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
small { opacity: .75; }
button { font: inherit; padding: .3rem 1rem; }
#error { color: #d33; }
h3 { font-size: 1rem; margin: 1rem 0 .3rem; }
.seg { border: 1px solid #8888; padding: .3rem .5rem; margin: .5rem 0; }
.seg h4 { margin: 0; font-size: .95rem; font-family: monospace; }
.bd { margin: .3rem 0; }
.bd > div { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: .3rem; }
figure { margin: 0; }
figure img { display: block; width: 100%; height: auto; border: 3px solid; box-sizing: border-box; }
figure.keep img { border-color: #2a2; }
figure.drop img { border-color: #888; border-style: dashed; opacity: .8; }
figcaption { font-size: .8rem; line-height: 1.3; }
#frames-note { color: #c80; }
#tail { display: grid; grid-template-columns: repeat(auto-fill, minmax(9rem, 1fr)); gap: .3rem;
        max-height: 40rem; overflow-y: auto; border: 1px solid #8888; padding: .3rem; }
#tail:empty { display: none; }
#tail figure { cursor: pointer; }
#end-error { color: #d33; }
</style>
</head>
<body>
<h1>cmcut</h1>

<h2>1. 録画ファイル</h2>
<div id="recorded">読み込み中…</div>

<h2>2. 保持区間</h2>
<p><button id="detect" disabled>CM区間を検出</button></p>
<textarea id="segments" rows="8" spellcheck="false" aria-label="保持区間"></textarea>
<small>残す区間を1行に「開始秒 終了秒」で表示します。この欄は検出結果の確認・修正用です。
修正した時刻は、実行時にその時刻以降で最も近いキーフレームへ自動で合わせます。</small>

<h3>境界フレーム</h3>
<p><button id="frames-btn" disabled>現在の区間で境界フレームを再生成</button></p>
<small>各保持区間の開始（CM→本編）と終了（本編→CM）の切断点について、-1秒・直前・直後・+1秒のフレームを表示します。
緑枠が残るフレーム、灰色の点線枠が除去されるフレームです。時刻はファイル先頭からの位置で、実行時と同じくキーフレームへ合わせた後のものです。</small>
<p id="frames-note" role="status"></p>
<div id="frames"></div>

<h3>末尾フレーム</h3>
<small>録画の末尾3分間を2秒間隔で並べます（「CM区間を検出」の完了時に生成）。最後の保持区間の内側に残ったCMや番宣は
境界フレームには現れないので、ここで始まる位置を探し、下の「終了位置」に指定してください。画像をクリックするとその時刻が入ります。
緑枠は現在の最後の区間の終わり（終了位置を指定していればその位置）より前、灰色の点線枠は後ろのフレームです（キーフレームへ合わせる前の目安）。</small>
<p id="tail-note" role="status"></p>
<div id="tail"></div>

<h3>終了位置</h3>
<p><label>終了位置（任意。秒数、または「分:秒」「時:分:秒」。ファイル先頭からの位置）
<input type="text" id="end-pos" inputmode="decimal" spellcheck="false" placeholder="例: 1745.5 / 29:05 / 0:29:05.5"></label></p>
<p id="end-error" role="alert"></p>
<small>指定すると、エンコード実行時（と境界フレームの再生成時）に<strong>最後の保持区間の終わり</strong>をこの位置に置き換えてから処理します。
保持区間を手で書き換えた場合も、書き換えた後の欄の最後の区間に適用されます。空なら区間の欄のとおりです。
最後の区間の開始以前や録画の長さを超える値はエラーになり、実行されません。
終了は他の区間と同じく、この時刻以降で最も近いキーフレームへ合わせる（最大で1GOP、0.5秒程度後ろへずれる）ので、
CMが始まる時刻より少し手前を指定し、境界フレームを再生成して切れ目を確認してください。</small>

<h2>3. 成果物</h2>
<label><input type="radio" name="mode" value="master" checked> マスター作成（cut4方式・マスターTSのみ）</label>
<label><input type="radio" name="mode" value="apple"> マスター＋Apple 1080p60エンコード（マスターTS＋MP4）</label>
<p><label>出力名（任意・拡張子なし。空なら入力ファイル名）
<input type="text" id="name"></label></p>
<p><button id="run" disabled>エンコード実行</button></p>

<p id="error" role="alert"></p>

<h2>状態</h2>
<p id="status">ジョブなし</p>
<pre id="log" hidden></pre>
<div id="verifybox" hidden><h2>検証結果</h2><pre id="verify"></pre></div>

<h2>完成ファイル</h2>
<small>マスターは <code>.ts</code>、Apple 1080p60エンコードは <code>_Apple1080p60.mp4</code> です。</small>
<ul id="outputs"></ul>

<script>
const $ = id => document.getElementById(id);
const STATUS = {running: "実行中", done: "完了", warning: "完了（検証で異常あり。検証結果を確認してください）", failed: "失敗"};
const KIND = {detect: "CM区間の検出", run: "エンコード", frames: "境界フレームの生成"};
const segments = {};   // 入力ファイルごとの区間。別ファイルの区間を誤って使わないため
const frames = {};     // 入力ファイルごとの境界フレーム {job, data, stale}
const tails = {};      // 入力ファイルごとの末尾フレーム {job, data}
const ends = {};       // 入力ファイルごとの終了位置の入力
let selected = null, running = true, seen = null;

function size(n) {
  return n >= 1e9 ? (n / 1e9).toFixed(2) + " GB" : (n / 1e6).toFixed(1) + " MB";
}
function info(f) {
  const s = document.createElement("small");
  s.textContent = ` ${size(f.size)} / ${new Date(f.mtime * 1000).toLocaleString("ja-JP")}`;
  return s;
}
function buttons() {
  $("detect").disabled = running || selected === null;
  $("run").disabled = $("frames-btn").disabled =
    running || selected === null || !$("segments").value.trim();
}
function el(tag, props, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
}
function renderFrames() {
  const f = selected === null ? null : frames[selected];
  $("frames-note").textContent = !f ? "" : !f.data
    ? "境界フレームを生成できませんでした（ログを確認し、再生成してください）"
    : f.stale ? "保持区間が編集されています。表示中のフレームは編集前の区間のものです（再生成で更新できます）" : "";
  if (!f || !f.data) { $("frames").replaceChildren(); return; }
  const {segments: segs, boundaries} = f.data;
  $("frames").replaceChildren(...segs.map((seg, i) => {
    const box = el("div", {className: "seg"},
      el("h4", {textContent: `区間${i + 1}: ${seg.start.toFixed(6)} ${seg.end.toFixed(6)}`
        + `（${(seg.end - seg.start).toFixed(1)}秒）`}));
    for (const b of boundaries.filter(b => b.segment === i + 1)) {
      const title = b.kind === "start" ? "開始（CM→本編）" : "終了（本編→CM）";
      box.append(el("div", {className: "bd"}, el("small", {textContent: title}),
        el("div", {}, ...b.frames.map(fr => el("figure", {className: fr.side === "保持" ? "keep" : "drop"},
          el("img", {src: `/frames/${f.job}/${fr.file}`, alt: `${title} ${fr.label}`, loading: "lazy",
                     width: 320, height: 180}),
          el("figcaption", {textContent: `${fr.label} ${fr.clock}（${fr.side}）`}))))));
    }
    return box;
  }));
}
// 終了位置(サーバーのparse_positionと同じ形式)。空ならnull、不正ならNaN。
function parsePos(s) {
  s = s.normalize("NFKC").trim();
  if (!s) return null;
  const parts = s.split(":"), last = parts[parts.length - 1];
  if (parts.length > 3 || !/^[0-9]+(\.[0-9]+)?$/.test(last)
      || !parts.slice(0, -1).every(p => /^[0-9]+$/.test(p))) return NaN;
  const sec = parseFloat(last), nums = parts.slice(0, -1).map(Number);
  if ((parts.length > 1 && sec >= 60) || (parts.length === 3 && nums[1] >= 60)) return NaN;
  return nums.reduce((t, n) => t * 60 + n, 0) * 60 + sec;
}
// 区間の欄の最後の区間 [開始, 終了]。読めなければnull。
function lastSegment() {
  const lines = $("segments").value.split("\n").map(l => l.split("#")[0].trim()).filter(Boolean);
  const m = lines.length && lines[lines.length - 1].match(/^([0-9]+(?:\.[0-9]+)?)\s+([0-9]+(?:\.[0-9]+)?)$/);
  return m ? [parseFloat(m[1]), parseFloat(m[2])] : null;
}
// 終了位置を確認して注意を出し、末尾フレームの色分けに使う終わりの時刻を返す。
function effectiveEnd() {
  const end = parsePos($("end-pos").value), last = lastSegment();
  let msg = "";
  if (Number.isNaN(end)) msg = "終了位置は秒数か「分:秒」「時:分:秒」で指定してください";
  else if (end !== null && last && end <= last[0])
    msg = `終了位置（${end}秒）が最後の区間の開始（${last[0]}秒）以前です。このままでは実行できません`;
  $("end-error").textContent = msg;
  return msg ? null : end ?? (last && last[1]);
}
function renderTail() {
  const t = selected === null ? null : tails[selected], box = $("tail");
  $("tail-note").textContent = t && !t.data ? "末尾フレームを生成できませんでした（ログを確認してください）" : "";
  const cut = effectiveEnd();
  if (!t || !t.data) { box.replaceChildren(); box.dataset.job = ""; return; }
  if (box.dataset.job !== t.job) {   // 画像は作り直さず、色分けだけを更新する
    box.dataset.job = t.job;
    box.replaceChildren(...t.data.frames.map(fr => {
      const label = fr.clock.replace(/\.000$/, "");
      const fig = el("figure", {title: "クリックで終了位置に指定"},
        el("img", {src: `/tail/${t.job}/${fr.file}`, alt: `末尾 ${label}`, loading: "lazy",
                   width: 320, height: 180}),
        el("figcaption", {textContent: `${label}（${fr.time}秒）`}));
      fig.dataset.time = fr.time;
      fig.onclick = () => { $("end-pos").value = label; endChanged(); };
      return fig;
    }));
  }
  for (const fig of box.children)
    fig.className = cut === null || +fig.dataset.time < cut ? "keep" : "drop";
}
function select(name) {
  selected = name;
  $("segments").value = segments[name] || "";
  $("end-pos").value = ends[name] || "";
  for (const r of document.querySelectorAll("input[name=input]")) r.checked = r.value === name;
  renderFrames();
  renderTail();
  buttons();
}
function endChanged() {
  if (selected !== null) {
    ends[selected] = $("end-pos").value;
    if (frames[selected] && !frames[selected].stale) { frames[selected].stale = true; renderFrames(); }
  }
  renderTail();
}
async function api(path, body) {
  const res = await fetch(path, body && {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error);
  return data;
}
async function loadFiles() {
  const data = await api("/api/files");
  $("recorded").replaceChildren(...data.recorded.map(f => {
    const label = document.createElement("label"), radio = document.createElement("input");
    radio.type = "radio"; radio.name = "input"; radio.value = f.name;
    radio.checked = f.name === selected;
    radio.onchange = () => select(f.name);
    label.append(radio, " " + f.name, info(f));
    return label;
  }));
  if (!data.recorded.length) $("recorded").textContent = "TSファイルがありません";
  $("outputs").replaceChildren(...data.outputs.map(f => {
    const li = document.createElement("li"), a = document.createElement("a");
    a.href = "/download/" + encodeURIComponent(f.name); a.textContent = f.name;
    li.append(a, info(f));
    return li;
  }));
}
async function showJob(job) {
  running = !!job && job.status === "running";
  if (job) {
    $("status").textContent = `${KIND[job.kind]}: ${STATUS[job.status]} — ${job.input}`
      + (job.name ? ` → ${job.name}` : "");
    const log = $("log"), follow = log.hidden || log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
    log.hidden = false;
    if (log.textContent !== job.log) log.textContent = job.log;
    if (follow) log.scrollTop = log.scrollHeight;
    $("verifybox").hidden = !job.verify;
    $("verify").textContent = job.verify;
    if (!running && seen !== job.id) {   // 完了を最初に見たときだけ反映する
      seen = job.id;
      if (job.kind === "detect" && job.status === "done") {
        segments[job.input] = job.segments;
        ends[job.input] = "";   // 検出し直したら終了位置の指定は取り消す
        frames[job.input] = {job: job.id, data: job.frames, stale: false};
        tails[job.input] = {job: job.id, data: job.tail};
        if (selected === null || selected === job.input) select(job.input);
      }
      if (job.kind === "frames" && job.status === "done") {
        // 区間の欄は書き換えない(表示はスナップ後の時刻で、実行時も同じ時刻に合わせられる)。
        // ページを開き直した場合だけ、依頼した区間と終了位置を欄に戻す。
        if (segments[job.input] === undefined) segments[job.input] = job.requested;
        if (ends[job.input] === undefined) ends[job.input] = job.requested_end;
        frames[job.input] = {job: job.id, data: job.frames,
                             stale: segments[job.input] !== job.requested
                                    || ends[job.input] !== job.requested_end};
        if (selected === null || selected === job.input) select(job.input);
      }
      await loadFiles();
    }
  }
  buttons();
}
async function poll() {
  try {
    await showJob(await api("/api/job"));
  } catch (e) {
    $("status").textContent = "サーバーに接続できません（再試行中）";
  }
  setTimeout(poll, 2000);
}
async function start(path, body) {
  $("error").textContent = "";
  running = true;
  buttons();
  try {
    await showJob(await api(path, body));
  } catch (e) {
    $("error").textContent = e.message;   // ボタンの状態は次のポーリングで戻る
  }
}
$("segments").oninput = () => {
  if (selected !== null) {
    segments[selected] = $("segments").value;
    if (frames[selected] && !frames[selected].stale) { frames[selected].stale = true; renderFrames(); }
  }
  renderTail();
  buttons();
};
$("end-pos").oninput = endChanged;
$("detect").onclick = () => start("/api/detect", {input: selected});
$("frames-btn").onclick = () => start("/api/frames", {
  input: selected, segments: $("segments").value, end: $("end-pos").value});
$("run").onclick = () => start("/api/run", {
  input: selected, segments: $("segments").value, end: $("end-pos").value, name: $("name").value,
  mode: document.querySelector("input[name=mode]:checked").value});
loadFiles().catch(e => { $("error").textContent = e.message; }).then(poll);
</script>
</body>
</html>
"""


def stop(signum, frame):
    # コンテナのPID 1なので、SIGTERMを明示的に処理しないとpodman stopが強制終了待ちになる。
    job = current_job
    if job and job.status == "running":
        try:
            os.killpg(job.process.pid, signal.SIGTERM)
            job.process.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
    os._exit(0)


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    os.makedirs(OUT, exist_ok=True)
    os.makedirs(JOBS, exist_ok=True)
    print(f"cmcut WebUI: ポート{PORT}で待ち受け", flush=True)
    ThreadingHTTPServer(("", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
