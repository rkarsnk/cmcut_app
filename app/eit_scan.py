"""録画TSのEITを読み、「現在イベント」の切り替わり位置を探す調査用スクリプト。

使い方: eit_scan.py [--step-mb 4] <TSファイル>
  例: podman exec cmcut python3 /app/eit_scan.py /recorded/番組.ts

録画の頭(前の番組のエンディングが混ざる部分)と尻尾(末尾のCMが次のイベント側に
入っているか)を、EIT[p/f]の現在イベントの切り替わりで確定できるか試すためのもの。

TSを--step-mbごとの区間に分けて読み、各区間の末尾の時点で最後に得られていた現在
イベントを比べる。したがって実際の切り替わりは、表示した位置とその1つ前のサンプル
位置の間にある。推定秒は全体尺をファイル上の位置で線形換算した目安で、ffprobeで
尺を取れなければ省略する。EITには同じTSの他サービスの分も載るので、サービスごとに
分けて追う。

イベント名(short_event_descriptor)はARIB文字コードのデコードが複雑なので扱わない。
event_idと時刻だけを表示する。標準ライブラリのみを使う。

ARIBのEITのstart_timeはJSTで記録されているため変換しない。
"""

import argparse
import json
import os
import subprocess
import sys
from collections import namedtuple
from datetime import datetime, timedelta

MB = 1024 * 1024
PACKET = 188
SYNC = b"\x47"
SYNC_RUN = 5  # 同期位置とみなすのに必要な、188バイト間隔の同期バイトの連続数
PID_EIT = 0x12
TABLE_PF_ACTUAL = 0x4E  # present/following, actual TS
RUNNING = 4
MJD_EPOCH = 40587  # 1970-01-01

# start_timeに足してJSTにする時差。
# ARIBのEITのstart_timeはJSTで記録されているため変換しない(0にする)。
START_TIME_OFFSET = timedelta(0)

Event = namedtuple("Event", "event_id start duration running_status")


def find_sync(buf, start=0):
    """同期バイトが188バイト間隔で続く最初の位置を返す(なければ-1)。"""
    pos = buf.find(SYNC, start)
    while pos >= 0:
        if buf[pos:pos + PACKET * SYNC_RUN:PACKET] == SYNC * SYNC_RUN:
            return pos
        pos = buf.find(SYNC, pos + 1)
    return -1


def split_packets(buf):
    """bufからPID 0x12のパケットを抜き出し、(パケットの列, 次回へ回す残り)を返す。"""
    packets = []
    pos = 0
    while (count := (len(buf) - pos) // PACKET) > 0:
        sync = buf[pos:pos + count * PACKET:PACKET]
        good = count - len(sync.lstrip(SYNC))
        end = pos + good * PACKET
        # 全パケットをPythonのループで回すと遅いので、PID下位バイトの列だけを検索する。
        pid_low = buf[pos + 2:end:PACKET]
        i = pid_low.find(PID_EIT)
        while i >= 0:
            at = pos + i * PACKET
            if buf[at + 1] & 0x1F == 0:
                packets.append(buf[at:at + PACKET])
            i = pid_low.find(PID_EIT, i + 1)
        pos = end
        if good < count:
            # 途中で同期が外れたら取り直す。見つからなければ末尾だけ残して次の区間に任せる。
            found = find_sync(buf, pos)
            if found < 0:
                pos = max(pos, len(buf) - PACKET * SYNC_RUN)
                break
            pos = found
    return packets, buf[pos:]


class SectionAssembler:
    """1つのPIDのパケットからセクションを復元する。

    バッファは区間をまたいで持ち続ける。空のときは、次のPUSIを待っている状態。
    """

    def __init__(self):
        self.buf = b""
        self.counter = None

    def feed(self, packet):
        """パケットを1つ渡し、完成したセクションのリストを返す。"""
        if packet[1] & 0x80 or packet[3] & 0xC0:  # 伝送エラー、スクランブル
            return []
        control = packet[3] >> 4 & 3
        if not control & 1:  # ペイロードなし
            return []
        counter = packet[3] & 0x0F
        if counter == self.counter:  # 同じパケットの再送
            return []
        if self.counter is not None and counter != (self.counter + 1) & 0x0F:
            self.buf = b""  # 欠落があったので、作りかけのセクションは捨てる
        self.counter = counter

        start = 4
        if control & 2:
            start += 1 + packet[4]  # adaptation field
        payload = packet[start:]
        if not payload:
            return []

        if not packet[1] & 0x40:
            if not self.buf:
                return []
            self.buf += payload
            return self._cut()

        # PUSIあり: pointer_fieldのバイト数だけ前のセクションの続きがあり、その後が新しい
        # セクションの先頭になる。
        head = 1 + payload[0]
        if head > len(payload):
            self.buf = b""
            return []
        sections = []
        if self.buf:
            self.buf += payload[1:head]
            sections = self._cut()
        self.buf = payload[head:]
        return sections + self._cut()

    def _cut(self):
        """バッファの先頭から、section_length分そろったセクションを切り出す。"""
        sections = []
        while self.buf:
            if self.buf[0] == 0xFF:  # 以降はスタッフィング
                self.buf = b""
                break
            if len(self.buf) < 3:
                break
            length = 3 + ((self.buf[1] & 0x0F) << 8 | self.buf[2])
            if len(self.buf) < length:
                break
            sections.append(self.buf[:length])
            self.buf = self.buf[length:]
        return sections


def parse_bcd_time(data):
    """BCD 3バイト(時分秒)をtimedeltaにする。未定義(全ビット1)や不正な値はNone。"""
    digits = data.hex()
    if not digits.isdecimal():
        return None
    return timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]), seconds=int(digits[4:]))


def parse_start_time(data):
    """MJD 2バイト+BCD 3バイトをJSTのdatetimeにする。未定義や不正な値はNone。"""
    clock = parse_bcd_time(data[2:])
    if clock is None:
        return None
    days = int.from_bytes(data[:2], "big") - MJD_EPOCH
    return datetime(1970, 1, 1) + timedelta(days=days) + clock + START_TIME_OFFSET


def parse_present(section):
    """EIT[p/f]のセクションから(service_id, 現在イベント)を返す。対象外ならNone。"""
    if section[0] != TABLE_PF_ACTUAL or len(section) < 18:
        return None
    # p/fはsection_number 0が現在、1が次のイベント。1も見ると、running_statusが
    # 未定義の放送では先頭イベントでの代用により次のイベントを現在と取り違える。
    if not section[5] & 1 or section[6] != 0:
        return None
    events = []
    pos = 14
    end = len(section) - 4  # 末尾はCRC
    while pos + 12 <= end:
        flags = int.from_bytes(section[pos + 10:pos + 12], "big")
        events.append(Event(int.from_bytes(section[pos:pos + 2], "big"),
                            parse_start_time(section[pos + 2:pos + 7]),
                            parse_bcd_time(section[pos + 7:pos + 10]),
                            flags >> 13))
        pos += 12 + (flags & 0x0FFF)
    if not events:
        return None
    present = next((e for e in events if e.running_status == RUNNING), events[0])
    return int.from_bytes(section[3:5], "big"), present


def scan(f, step):
    """stepバイトごとの[(区間末尾の位置, {service_id: 現在イベント})]を返す。"""
    samples = []
    present = {}
    assembler = SectionAssembler()
    rest = b""
    pos = 0
    while chunk := f.read(step):
        if pos == 0 and find_sync(chunk + f.peek(PACKET * SYNC_RUN)) < 0:
            sys.exit("TSの同期バイトが見つからない(188バイトパケットのTSではない)")
        pos += len(chunk)
        packets, rest = split_packets(rest + chunk)
        for packet in packets:
            for section in assembler.feed(packet):
                if found := parse_present(section):
                    service, event = found
                    present[service] = event
        samples.append((pos, dict(present)))
    return samples


def probe_duration(path):
    """全体尺(秒)を返す。ffprobeがない・失敗したときはNone。"""
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json",
           "file:" + path]
    try:
        result = subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return float(json.loads(result.stdout)["format"]["duration"])
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        return None


def describe(event):
    if event is None:
        return "不明(EIT未取得)"
    start = f"{event.start:%Y-%m-%d %H:%M:%S}" if event.start else "未定"
    duration = str(event.duration) if event.duration is not None else "未定"
    return f"event_id {event.event_id} (0x{event.event_id:04X}) / 開始 {start} JST / 長さ {duration}"


def report(samples, service, position):
    """1サービス分の、最初・最後のサンプルと現在イベントが変わったサンプルを表示する。"""
    switches = 0
    previous = None
    for i, (pos, present) in enumerate(samples):
        event = present.get(service)
        labels = []
        if i == 0:
            labels.append("最初")
        elif event and not previous:
            labels.append("EIT取得開始")
        elif event and event.event_id != previous.event_id:
            labels.append("切り替わり候補")
            switches += 1
        if i == len(samples) - 1:
            labels.append("最後")
        if labels:
            print(f"  {position(pos)}: {describe(event)} [{'・'.join(labels)}]")
        previous = event
    print(f"  切り替わり候補: {switches}件")


def step_bytes(text):
    """--step-mbの値をバイト数にする。"""
    try:
        step = int(float(text) * MB)
    except (ValueError, OverflowError):
        step = 0
    if step < PACKET:
        raise argparse.ArgumentTypeError(f"正の数で指定する: {text}")
    return step


def main():
    parser = argparse.ArgumentParser(description="録画TSのEITから現在イベントの切り替わり位置を探す")
    parser.add_argument("ts", help="TSファイル")
    parser.add_argument("--step-mb", type=step_bytes, default="4", metavar="MB", dest="step",
                        help="サンプリング間隔(MB、デフォルト4)")
    args = parser.parse_args()

    try:
        with open(args.ts, "rb") as f:
            samples = scan(f, args.step)
    except OSError as e:
        sys.exit(f"{args.ts}: ファイルを読めない ({e.strerror})")
    if not samples:
        sys.exit(f"{args.ts}: ファイルが空")

    size = samples[-1][0]
    total = probe_duration(args.ts)

    def position(pos):
        text = f"{pos / MB:.1f}MB"
        return text if total is None else f"{text} (推定 {pos / size * total:.1f}秒)"

    print(f"■ {os.path.basename(args.ts)}")
    length = "不明(ffprobeで取得できないため推定秒は省略)" if total is None else f"{total:.1f}秒"
    print(f"  サイズ {size / MB:.1f}MB / 全体尺 {length}"
          f" / サンプリング間隔 {args.step / MB:g}MB ({len(samples)}点)")
    print("  注: 実際の切り替わりは、表示位置とその1つ前のサンプル位置の間にある。")

    services = sorted(samples[-1][1])
    if not services:
        print()
        print("■ 現在イベント")
        report(samples, None, position)
        sys.exit("EIT[p/f] (PID 0x12, table_id 0x4E)の現在イベントが見つからない")
    for service in services:
        print()
        print(f"■ サービス {service} (0x{service:04X})")
        report(samples, service, position)
    return 0


if __name__ == "__main__":
    sys.exit(main())
