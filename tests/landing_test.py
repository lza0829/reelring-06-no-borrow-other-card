#!/usr/bin/env python3
"""落点走查：一帧从后挡送进来时，最终落在哪一台的槽上。

只看落点这件事：
  1. 后挡四槽封满、前挡留出槽 5 为空，后挡再送满一段所需的帧。
     采集回执要写出这段落在哪一台、哪一个槽；片段册的机位列和索引行的
     机位列必须相同；圆盘只在所属那一台画出新段。
  2. 两台都满时再送：不许冒出第三台，也不许新建空卡；只盖后挡自己最旧
     的一段，前挡原有的封口一行不能动。
  3. 前挡满后挡有空时方向反过来。
  4. 规则改成停录后重放：坐进前挡时段落出现在前挡，前挡继续录；两台都满
     时这一帧被拒绝，前挡槽 5 一行不变。
  5. 写到一半断开（掉电）：两台已封口行数回到送之前。
  6. 槽位还没定、帧已经入账时掐断进程：重启后两台封口行数回到送之前，
     已经落定的归属还在。

用法（先装后端依赖）：
    python3 -m venv .venv
    .venv/bin/pip install -r backend/requirements.txt
    .venv/bin/python tests/landing_test.py

脚本先在现画面上失败，改到和所听的落点一致再算过。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
PORT = int(os.environ.get("LANDING_PORT", "12677"))
BASE = f"http://127.0.0.1:{PORT}/api"


# ---------------------------------------------------------------- HTTP 小工具

def _url(path: str) -> str:
    return BASE + urllib.parse.quote(path, safe="/?=&")


def http(method: str, path: str, body=None, timeout=15):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        _url(path),
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read().decode("utf-8")
            return res.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            payload = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            payload = {"raw": raw}
        return e.code, payload


def get(path: str):
    status, body = http("GET", path)
    if status != 200:
        raise AssertionError(f"GET {path} -> {status} {body}")
    return body


def post(path: str, body=None, expect=(200,)):
    status, payload = http("POST", path, body or {})
    if status not in expect:
        raise AssertionError(f"POST {path} -> {status} {payload}")
    return payload


# ---------------------------------------------------------------- 服务进程

class Server:
    def __init__(self, db: Path, port: int = PORT, extra_env=None):
        self.db = db
        self.port = port
        self.env_extra = dict(extra_env or {})
        self.proc = None

    def __enter__(self):
        env = os.environ.copy()
        env["REELRING_DB"] = str(self.db)
        env.pop("REELRING_CRASH_AFTER_ACCOUNT", None)
        env.update(self.env_extra)
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--app-dir", str(BACKEND),
                "--host", "127.0.0.1", "--port", str(self.port),
                "--log-level", "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("服务进程提前退出，起不来")
            try:
                status, _ = http("GET", "/健康", timeout=1)
                if status == 200:
                    return self
            except (urllib.error.URLError, ConnectionError, OSError):
                pass
            time.sleep(0.1)
        raise RuntimeError("服务 20 秒内没起来")

    def __exit__(self, *exc):
        self.stop()
        return False

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def wait_dead(self, timeout=15) -> bool:
        try:
            self.proc.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False


# ---------------------------------------------------------------- 棋盘读法

def cameras():
    return {c["name"]: c for c in get("/机位")}


def face(cam_id: int):
    return get(f"/环面?camera_id={cam_id}")


def slots(cam_id: int):
    return {s["slot_no"]: s for s in face(cam_id)["slots"]}


def card_rows():
    return get("/卡面")


def sealed_count(cam_id: int) -> int:
    for row in card_rows():
        if row["camera_id"] == cam_id:
            return row["sealed"]
    raise AssertionError("卡面里找不到这台机位")


def segment_by_id(seg_id: int):
    for row in get("/片段"):
        if row["id"] == seg_id:
            return row
    return None


def index_row_for(seg_id: int):
    for row in get("/索引"):
        if row["segment_id"] == seg_id:
            return row
    return None


def push(cam_id: int):
    status, payload = http("POST", "/采集/送帧", {"camera_id": cam_id})
    return status, payload


def fill_segments(cam_id: int, n: int):
    """按每段帧数把 n 段录满。"""
    per = get("/环规")["frames_per_seg"]
    last = None
    for _ in range(n * per):
        status, last = push(cam_id)
        if status != 200:
            raise AssertionError(f"送帧失败 {status} {last}")
    return last


# ---------------------------------------------------------------- 断言账本

class Checks:
    def __init__(self, name: str):
        self.name = name
        self.failures = []

    def eq(self, actual, expected, what: str):
        if actual != expected:
            self.failures.append(f"{what}: 期望 {expected!r}，实际 {actual!r}")

    def true(self, cond, what: str):
        if not cond:
            self.failures.append(what)

    def contains(self, haystack, needle, what: str):
        if needle not in (haystack or ""):
            self.failures.append(f"{what}: {needle!r} 不在 {haystack!r} 中")


# ---------------------------------------------------------------- 场景

def setup(root: Path):
    db = root / "reelring.db"
    server = Server(db)
    server.__enter__()
    cams = cameras()
    front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
    post(f"/机位/{front}/开录")
    post(f"/机位/{rear}/开录")
    return server, db, front, rear


def scenario_landing_on_front(tmp: Path, checks: Checks):
    """后挡满、前挡槽 5 空：这一帧落在前挡槽 5。"""
    root = tmp / "a"
    root.mkdir()
    server, db, front, rear = setup(root)
    try:
        # 前挡：0、1 是种子里已封口的；再录 2、3、4，留槽 5。
        fill_segments(front, 3)
        # 后挡：四槽全封满。
        fill_segments(rear, 4)

        fslots = slots(front)
        rslots = slots(rear)
        checks.eq([fslots[n]["state"] for n in range(5)], ["已封口"] * 5, "前挡槽 0-4 应已封口")
        checks.eq(fslots[5]["state"], "空", "前挡槽 5 应留空")
        checks.eq([rslots[n]["state"] for n in range(4)], ["已封口"] * 4, "后挡四槽应封满")
        front_before = {n: fslots[n]["segment_id"] for n in range(5)}
        front_sealed_before = sealed_count(front)
        rear_sealed_before = sealed_count(rear)

        # 后挡再送满一段所需的帧。
        receipts = []
        for _ in range(get("/环规")["frames_per_seg"]):
            status, receipt = push(rear)
            checks.eq(status, 200, "后挡送帧应被接受")
            receipts.append(receipt or {})

        # 采集回执写出这段最终属于哪台、哪个槽。
        for i, r in enumerate(receipts, start=1):
            checks.eq(r.get("camera_name"), "前挡", f"第 {i} 帧回执的归属机位")
            checks.eq(r.get("slot_no"), 5, f"第 {i} 帧回执的槽")

        last = receipts[-1]
        checks.eq(last.get("state"), "已封口", "第四帧应把这一段封口")
        seg_id = last.get("id")

        fslots = slots(front)
        rslots = slots(rear)
        checks.eq(fslots[5]["state"], "已封口", "新段应封在前挡槽 5")
        checks.eq(fslots[5]["frames"], 4, "前挡槽 5 的帧数")
        checks.eq(sealed_count(front), front_sealed_before + 1, "前挡已封口行数 +1")
        checks.eq(sealed_count(rear), rear_sealed_before, "后挡已封口行数不变")

        # 前挡原有的封口不能被这次盖掉。
        for n, old_id in front_before.items():
            checks.eq(fslots[n]["segment_id"], old_id, f"前挡槽 {n} 原封口不应被盖")

        # 圆盘只在所属那一台画出新段。
        checks.eq(fslots[5]["segment_id"], seg_id, "前挡圆盘应画出新段")
        checks.true(
            all(s["segment_id"] != seg_id for s in rslots.values()),
            "后挡圆盘不应画出这一新段",
        )

        # 片段册的机位列和索引行的机位列相同。
        seg = segment_by_id(seg_id)
        idx = index_row_for(seg_id)
        checks.true(seg is not None, "片段册里应有这一段")
        checks.true(idx is not None, "索引里应有这一段")
        checks.eq((seg or {}).get("camera_name"), "前挡", "片段册的机位列")
        checks.eq((idx or {}).get("camera_name"), "前挡", "索引行的机位列")
        checks.eq((idx or {}).get("slot_no"), 5, "索引行的槽")
        checks.eq((idx or {}).get("state"), "已提交", "索引行应已提交")

        # 卡面占用对得上。
        checks.eq(sealed_count(front), 6, "前卡已封口数")

        # 没有冒出第三台。
        checks.eq(len(cameras()), 2, "机位仍是两台")
        checks.eq(len(card_rows()), 2, "卡仍是两张")
    finally:
        server.stop()

    # 重启之后归属还在。
    with Server(db):
        fslots = slots(front)
        checks.eq(fslots[5]["state"], "已封口", "重启后前挡槽 5 仍是已封口")
        checks.eq(fslots[5]["segment_id"], seg_id, "重启后新段仍在前挡槽 5")
        seg = segment_by_id(seg_id)
        idx = index_row_for(seg_id)
        checks.eq((seg or {}).get("camera_name"), "前挡", "重启后片段册机位")
        checks.eq((idx or {}).get("camera_name"), "前挡", "重启后索引行机位")


def scenario_both_full(tmp: Path, checks: Checks):
    """两台都满：不造第三台，只盖后挡自己最旧，前挡封口不动。"""
    root = tmp / "b"
    root.mkdir()
    with Server(root / "reelring.db") as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(front, 4)   # 6 槽全满
        fill_segments(rear, 4)    # 4 槽全满

        front_before = {n: s["segment_id"] for n, s in slots(front).items()}
        front_sealed = sealed_count(front)
        rear_oldest = min(
            (s for s in slots(rear).values() if s["state"] == "已封口"),
            key=lambda s: s["seq"],
        )

        status, receipt = push(rear)
        checks.eq(status, 200, "两台都满、覆盖最旧时这一帧应被接受")
        receipt = receipt or {}
        checks.eq(receipt.get("camera_name"), "后挡", "这一帧死守后挡自己的卡")
        checks.eq(receipt.get("slot_no"), rear_oldest["slot_no"], "盖后挡自己最旧的那一段")

        # 前挡原有封口一行不变。
        checks.eq(
            {n: s["segment_id"] for n, s in slots(front).items()},
            front_before,
            "前挡封口不应被后挡这次盖掉",
        )
        checks.eq(sealed_count(front), front_sealed, "前挡已封口行数不变")
        checks.eq(sealed_count(rear), 3, "后挡只把自己最旧的一段换成在写")

        # 不造第三台、不新建空卡。
        checks.eq(len(cameras()), 2, "没有冒出第三台机位")
        checks.eq(len(card_rows()), 2, "没有新建空卡")
        checks.true(
            all(row["camera_id"] in (front, rear) for row in card_rows()),
            "卡面只属于原有的两台",
        )


def scenario_reverse(tmp: Path, checks: Checks):
    """前挡满、后挡有空：方向反过来，落在后挡。"""
    root = tmp / "c"
    root.mkdir()
    with Server(root / "reelring.db") as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(front, 4)   # 前挡六槽全满
        checks.eq(slots(rear)[0]["state"], "空", "后挡槽 0 应留空")

        status, receipt = push(front)
        checks.eq(status, 200, "前挡满时这一帧应被接受")
        receipt = receipt or {}
        checks.eq(receipt.get("camera_name"), "后挡", "方向反过来，落到后挡")
        checks.eq(receipt.get("slot_no"), 0, "落在后挡第一个空槽")
        checks.eq(slots(rear)[0]["state"], "写入中", "后挡圆盘画出这一新段")
        checks.eq(sealed_count(front), 6, "前挡封口不动")


def scenario_stop_policy(tmp: Path, checks: Checks):
    """规则改成停录：坐进前挡；两台都满才拒绝。"""
    root = tmp / "d"
    root.mkdir()
    with Server(root / "reelring.db") as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(rear, 4)    # 后挡满
        fill_segments(front, 3)   # 前挡槽 0-4 封口，槽 5 空
        post("/环规", {"frames_per_seg": 4, "full_policy": "停录"})

        status, receipt = push(rear)
        checks.eq(status, 200, "停录规则下前挡有空槽，这一帧应被接受")
        receipt = receipt or {}
        checks.eq(receipt.get("camera_name"), "前挡", "这一帧坐进前挡")
        checks.eq(receipt.get("slot_no"), 5, "落在前挡槽 5")
        checks.eq(slots(front)[5]["state"], "写入中", "段落出现在前挡")
        checks.eq(cameras()["前挡"]["rec_state"], "录制中", "不应去停前挡")
        checks.eq(cameras()["后挡"]["rec_state"], "录制中", "后挡也还在录")

        # 把这一段录满，两台都满。
        for _ in range(3):
            status, _r = push(rear)
            checks.eq(status, 200, "续写同一段应被接受")
        checks.eq(slots(front)[5]["state"], "已封口", "前挡槽 5 已封口")
        seg_id = slots(front)[5]["segment_id"]
        front_sealed = sealed_count(front)
        checks.eq(front_sealed, 6, "前挡六槽全封满")

        # 两台都满、停录：这一帧被拒绝，前挡槽 5 一行不变。
        status, err = push(rear)
        checks.eq(status, 409, "两台都满、停录时这一帧应被拒绝")
        checks.contains(json.dumps(err, ensure_ascii=False), "卡满", "拒绝理由要提到卡满")
        checks.eq(slots(front)[5]["segment_id"], seg_id, "前挡槽 5 不应变")
        checks.eq(slots(front)[5]["state"], "已封口", "前挡槽 5 仍是原段")
        checks.eq(sealed_count(front), front_sealed, "前挡已封口行数不变")
        checks.eq(cameras()["前挡"]["rec_state"], "录制中", "前挡继续录")


def scenario_power_cut(tmp: Path, checks: Checks):
    """写到一半断开：两台已封口行数回到这一帧之前。"""
    root = tmp / "e"
    root.mkdir()
    db = root / "reelring.db"
    with Server(db) as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(rear, 4)
        fill_segments(front, 3)
        front_sealed_before = sealed_count(front)
        rear_sealed_before = sealed_count(rear)

        for _ in range(2):
            status, _r = push(rear)
            checks.eq(status, 200, "断开前送帧应被接受")
        seg_id = slots(front)[5]["segment_id"]
        checks.eq(slots(front)[5]["state"], "写入中", "断开前槽 5 正在写")

        post("/掉电", {"camera_id": rear})
        checks.eq(slots(front)[5]["state"], "空洞", "断开后这一段变成空洞")
        checks.eq(sealed_count(front), front_sealed_before, "前挡已封口行数回到送之前")
        checks.eq(sealed_count(rear), rear_sealed_before, "后挡已封口行数回到送之前")
        idx = index_row_for(seg_id)
        checks.eq((idx or {}).get("state"), "未提交", "索引仍未提交")

    with Server(db) as _s:
        checks.eq(slots(front)[5]["state"], "空洞", "重启后仍是空洞")
        checks.eq(sealed_count(front), front_sealed_before, "重启后前挡封口行数不变")
        checks.eq(sealed_count(rear), rear_sealed_before, "重启后后挡封口行数不变")


def scenario_crash_mid_account(tmp: Path, checks: Checks):
    """槽位未定、帧已入账时掐断：重启后两台封口行数回到送之前。"""
    root = tmp / "f"
    root.mkdir()
    db = root / "reelring.db"
    with Server(db) as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(rear, 4)
        # 前挡 0-4 封口，槽 5 空；槽 4 还开着一条已入账的段，好让“帧已入账”
        # 那一下掐断点落在一段正在写的片段上。
        fill_segments(front, 3)
        for _ in range(3):
            status, _r = push(front)
            checks.eq(status, 200, "掐断前送帧应被接受")
        seg_id = slots(front)[5]["segment_id"]
        checks.eq(slots(front)[5]["frames"], 3, "掐断前槽 5 已入账三帧")
        front_sealed_before = sealed_count(front)
        rear_sealed_before = sealed_count(rear)

    # 带掐断点重启，送那一帧：帧入账后、封口/提交前进程直接死掉。
    crash = Server(db, extra_env={"REELRING_CRASH_AFTER_ACCOUNT": "1"})
    crash.__enter__()
    died = False
    try:
        http("POST", "/采集/送帧", {"camera_id": front})
    except (urllib.error.URLError, ConnectionError, OSError, TimeoutError):
        died = True
    finally:
        if crash.proc.poll() is None:
            died = crash.wait_dead(timeout=15)
        crash.stop()
    checks.true(died, "进程应在帧入账后掐断")

    with Server(db) as _s:
        checks.eq(slots(front)[5]["segment_id"], seg_id, "重启后还是原来那一段在写")
        checks.eq(slots(front)[5]["frames"], 3, "未提交的那一帧没有留下")
        checks.eq(slots(front)[5]["state"], "写入中", "重启后仍在写")
        checks.eq(sealed_count(front), front_sealed_before, "前挡封口行数回到送之前")
        checks.eq(sealed_count(rear), rear_sealed_before, "后挡封口行数回到送之前")

    # 再拉起一次，归属还在。
    with Server(db) as _s:
        checks.eq(slots(front)[5]["segment_id"], seg_id, "再次拉起后归属还在")


def scenario_crash_before_slot(tmp: Path, checks: Checks):
    """槽位还没定、这一帧刚进门就掐断：重启后两台封口行数不变，落点完好。"""
    root = tmp / "g"
    root.mkdir()
    db = root / "reelring.db"
    with Server(db) as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(front, 3)   # 前挡槽 0-4 封口，槽 5 空
        fill_segments(rear, 4)    # 后挡满
        front_sealed_before = sealed_count(front)
        rear_sealed_before = sealed_count(rear)
        front_face_before = slots(front)

    crash = Server(db, extra_env={"REELRING_CRASH_BEFORE_SLOT": "1"})
    crash.__enter__()
    died = False
    try:
        http("POST", "/采集/送帧", {"camera_id": rear})
    except (urllib.error.URLError, ConnectionError, OSError, TimeoutError):
        died = True
    finally:
        if crash.proc.poll() is None:
            died = crash.wait_dead(timeout=15)
        crash.stop()
    checks.true(died, "进程应在槽位定下之前掐断")

    with Server(db) as _s:
        checks.eq(sealed_count(front), front_sealed_before, "前挡封口行数不变")
        checks.eq(sealed_count(rear), rear_sealed_before, "后挡封口行数不变")
        checks.eq(slots(front)[5]["state"], "空", "前挡槽 5 仍是空的")
        checks.eq(
            {n: s["segment_id"] for n, s in slots(front).items()},
            {n: s["segment_id"] for n, s in front_face_before.items()},
            "前挡圆盘不该多出新段",
        )


def scenario_concurrent_pushes(tmp: Path, checks: Checks):
    """同一帧同时进来几次：只开一条在写片段，不会在同一槽上冒出两条。"""
    import threading

    root = tmp / "h"
    root.mkdir()
    with Server(root / "reelring.db") as _s:
        cams = cameras()
        front, rear = cams["前挡"]["id"], cams["后挡"]["id"]
        post(f"/机位/{front}/开录")
        post(f"/机位/{rear}/开录")
        fill_segments(front, 3)   # 前挡槽 0-4 封口，槽 5 空
        fill_segments(rear, 4)    # 后挡满

        results = []
        lock = threading.Lock()

        def one():
            status, payload = push(rear)
            with lock:
                results.append((status, payload))

        threads = [threading.Thread(target=one) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        checks.eq([s for s, _p in results], [200] * 4, "四帧同时进来都应被接受")
        ids = {p.get("id") for _s, p in results}
        checks.eq(len(ids), 1, "四帧应写进同一条在写片段")

        segs = [
            s
            for s in get("/片段")
            if s["camera_name"] == "前挡" and s["slot_no"] == 5
        ]
        checks.eq(len(segs), 1, "前挡槽 5 只应有一条片段")


SCENARIOS = [
    ("后挡满、前挡槽 5 空 → 落在前挡槽 5", scenario_landing_on_front),
    ("两台都满 → 不造第三台，只盖后挡自己最旧", scenario_both_full),
    ("前挡满、后挡有空 → 方向反过来", scenario_reverse),
    ("规则停录 → 前挡有空就坐过去，两台都满才拒绝", scenario_stop_policy),
    ("写到一半断开 → 两台封口行数回到送之前", scenario_power_cut),
    ("帧已入账时掐断 → 重启后封口行数不变、归属还在", scenario_crash_mid_account),
    ("槽位未定就掐断 → 重启后封口行数不变、前挡不变", scenario_crash_before_slot),
    ("同一帧并发进来 → 同一槽只开一条在写片段", scenario_concurrent_pushes),
]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="reelring-landing-"))
    total = 0
    failed = 0
    try:
        for name, fn in SCENARIOS:
            checks = Checks(name)
            try:
                fn(tmp, checks)
            except Exception as exc:  # noqa: BLE001 - 走查要把异常也记成失败
                checks.failures.append(f"场景跑崩了：{type(exc).__name__}: {exc}")
            total += 1
            if checks.failures:
                failed += 1
                print(f"FAIL  {name}")
                for f in checks.failures:
                    print(f"      - {f}")
            else:
                print(f"PASS  {name}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{total - failed}/{total} 个落点场景通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
