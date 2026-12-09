"""cmcutのWebUI(python3標準ライブラリのみ)。

LAN内利用前提。認証なしなので公開範囲はホストのLANに限ること。

/recordedのTSを選び、cmcut_pipeline.shを呼び出して結果を見せるだけの薄い画面で、
処理の中身(cut4方式)はすべてパイプライン側にある。同時に動かせるジョブは検出・
エンコード・境界フレーム生成を合わせて1つだけ。ジョブの状態はメモリ上にのみ持ち、再起動で
消える(完成ファイルは/work/out、区間・境界フレーム・検証結果は/work/jobs/<ジョブ>/に残る)。
成果物は「マスター作成」ならマスターTSのみ、「マスター＋Apple」ならそれに加えてApple
1080p60エンコードのMP4。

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


def read_frames(job_dir):
    """パイプラインが書いた境界フレームの一覧(frames/frames.json)。なければNone。"""
    try:
        with open(os.path.join(job_dir, "frames", "frames.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


class Job:
    """パイプラインの1回の実行。"""

    def __init__(self, kind, source, segments=None, name=None, apple=False, keyframes=None):
        self.id = f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09d}"
        self.kind = kind
        self.input = source
        self.name = name
        self.requested = segments  # 依頼された区間(UIで、生成後に編集されたかの判定に使う)
        self.status = "running"
        self.dir = os.path.join(JOBS, self.id)
        self.log = deque(maxlen=LOG_LINES)
        self.log_lock = threading.Lock()
        os.makedirs(self.dir)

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
            "requested": self.requested,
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
            self._frame(path[len("/frames/"):])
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

    def _frame(self, rest):
        # /frames/<ジョブID>/<画像名>。どちらも決まった形式の名前だけを受け付ける。
        job_id, _, name = rest.partition("/")
        path = os.path.join(JOBS, job_id, "frames", name)
        if not (JOB_ID.fullmatch(job_id) and FRAME_FILE.fullmatch(name)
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
function select(name) {
  selected = name;
  $("segments").value = segments[name] || "";
  for (const r of document.querySelectorAll("input[name=input]")) r.checked = r.value === name;
  renderFrames();
  buttons();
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
        frames[job.input] = {job: job.id, data: job.frames, stale: false};
        if (selected === null || selected === job.input) select(job.input);
      }
      if (job.kind === "frames" && job.status === "done") {
        // 区間の欄は書き換えない(表示はスナップ後の時刻で、実行時も同じ時刻に合わせられる)。
        // ページを開き直した場合だけ、依頼した区間を欄に戻す。
        if (segments[job.input] === undefined) segments[job.input] = job.requested;
        frames[job.input] = {job: job.id, data: job.frames,
                             stale: segments[job.input] !== job.requested};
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
  buttons();
};
$("detect").onclick = () => start("/api/detect", {input: selected});
$("frames-btn").onclick = () => start("/api/frames", {input: selected, segments: $("segments").value});
$("run").onclick = () => start("/api/run", {
  input: selected, segments: $("segments").value, name: $("name").value,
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
