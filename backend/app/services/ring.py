from __future__ import annotations
import os

from fastapi import HTTPException
from app.services.common import now_iso, row_dict

# 走查用掐断点：帧已经入账、还没封口/提交时把进程掐掉，验证重启后不留下半截封口。
CRASH_AFTER_ACCOUNT_ENV = "REELRING_CRASH_AFTER_ACCOUNT"
# 另一个掐断点：槽位还没定、这一帧刚进门就断电。
CRASH_BEFORE_SLOT_ENV = "REELRING_CRASH_BEFORE_SLOT"


def _crash_if_asked(env_name: str) -> None:
    if os.environ.get(env_name):
        os._exit(70)


def rules(conn):
    return conn.execute("SELECT * FROM ring_rules WHERE id=1").fetchone()


def camera(conn, camera_id: int):
    row = conn.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "机位不存在")
    return row


def card_for(conn, camera_id: int):
    row = conn.execute("SELECT * FROM media_cards WHERE camera_id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "这台机位没有卡")
    return row


def open_segment(conn, camera_id: int):
    """这台机位自己那条在写片段。

    片段可能坐在别的机位的卡上（段的主人记在 camera_id，送帧的机位记在
    ingest_camera_id），所以续写要按送帧机位找，而不是按卡的主人找。
    """
    return conn.execute(
        """SELECT * FROM segments
           WHERE COALESCE(ingest_camera_id, camera_id)=? AND state='写入中'
           ORDER BY id DESC LIMIT 1""",
        (camera_id,),
    ).fetchone()


def _next_seq(conn, owner_camera_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 AS n FROM segments WHERE camera_id=?",
        (owner_camera_id,),
    ).fetchone()
    return int(row["n"])


def _used_slots(conn, owner_camera_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT slot_no FROM segments WHERE camera_id=? AND state IN ('写入中','已封口')",
        (owner_camera_id,),
    ).fetchall()
    return {int(r["slot_no"]) for r in rows}


def _free_slot(conn, owner_camera_id: int) -> int | None:
    card = card_for(conn, owner_camera_id)
    used = _used_slots(conn, owner_camera_id)
    for n in range(int(card["slot_count"])):
        if n not in used:
            return n
    return None


def _overwrite_own_oldest(conn, camera_id: int) -> int:
    oldest = conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND state='已封口' ORDER BY seq ASC LIMIT 1",
        (camera_id,),
    ).fetchone()
    if not oldest:
        raise HTTPException(409, "没有可覆盖的封口片段")
    conn.execute("UPDATE segments SET state='已覆盖', index_state='作废' WHERE id=?", (oldest["id"],))
    conn.execute(
        "UPDATE index_lines SET state='作废', at=? WHERE segment_id=? AND state='已提交'",
        (now_iso(), oldest["id"]),
    )
    return int(oldest["slot_no"])


def choose_landing(conn, sender_id: int):
    """这一帧落在哪台、哪个槽。

    先看本卡；本卡没有空槽才去别的卡上找空槽（按机位号从前往后），段改记到
    那张卡的主人名下。所有卡都没有空槽时只剩一种落点：死守本卡——覆盖最旧
    就盖本卡自己最旧的一段，停录就拒绝。这里不会新建机位，也不会新建空卡。
    """
    own_free = _free_slot(conn, sender_id)
    if own_free is not None:
        return sender_id, own_free

    others = conn.execute(
        """SELECT c.id AS id FROM cameras c
           JOIN media_cards m ON m.camera_id=c.id
           WHERE c.id != ? ORDER BY c.id""",
        (sender_id,),
    ).fetchall()
    for row in others:
        other_id = int(row["id"])
        other_free = _free_slot(conn, other_id)
        if other_free is not None:
            return other_id, other_free

    rule = rules(conn)
    if rule["full_policy"] != "覆盖最旧":
        raise HTTPException(409, "卡满，按停录停下")
    return sender_id, _overwrite_own_oldest(conn, sender_id)


def start_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='录制中' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def stop_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def _receipt(conn, segment_id: int):
    """采集回执：这段最终属于哪台、哪个槽。机位取段的归属，不取送帧的机位。"""
    row = conn.execute(
        """SELECT s.*, c.name AS camera_name, c.rec_state, m.label AS card_label
           FROM segments s
           JOIN cameras c ON c.id=s.camera_id
           LEFT JOIN media_cards m ON m.camera_id=s.camera_id
           WHERE s.id=?""",
        (segment_id,),
    ).fetchone()
    return row_dict(row)


def push_frame(conn, camera_id: int):
    cam = camera(conn, camera_id)
    if cam["rec_state"] != "录制中":
        raise HTTPException(409, "机位未在录制")
    rule = rules(conn)
    seg = open_segment(conn, camera_id)
    if not seg:
        # 槽位还没定，这一帧先到了：此处被打断，绝不能留下半截落点。
        _crash_if_asked(CRASH_BEFORE_SLOT_ENV)
        owner_id, slot = choose_landing(conn, camera_id)
        cur = conn.execute(
            """INSERT INTO segments
                   (camera_id, ingest_camera_id, slot_no, seq, state, frames, index_state, opened_at)
               VALUES (?,?,?,?,'写入中',0,'未提交',?)""",
            (owner_id, camera_id, slot, _next_seq(conn, owner_id), now_iso()),
        )
        conn.execute(
            "INSERT INTO index_lines(segment_id, state, at) VALUES (?,?,?)",
            (cur.lastrowid, "未提交", now_iso()),
        )
        seg = conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()

    seg_id = int(seg["id"])
    frames = int(seg["frames"]) + 1
    # 先把这一帧入账，再决定封口/提交。这一步之后被打断，整笔还没提交，
    # 重启后两台卡上的封口行数仍是送帧之前的样子。
    conn.execute("UPDATE segments SET frames=? WHERE id=?", (frames, seg_id))
    _crash_if_asked(CRASH_AFTER_ACCOUNT_ENV)

    if frames >= int(rule["frames_per_seg"]):
        conn.execute(
            """UPDATE segments
               SET state='已封口', index_state='已提交', sealed_at=?
               WHERE id=?""",
            (now_iso(), seg_id),
        )
        conn.execute(
            "UPDATE index_lines SET state='已提交', at=? WHERE segment_id=? AND state='未提交'",
            (now_iso(), seg_id),
        )
    # 段和索引都在同一台名下：索引行只挂在段上，段的 camera_id 就是落点那台。
    return _receipt(conn, seg_id)


def power_cut(conn, camera_id: int):
    camera(conn, camera_id)
    seg = open_segment(conn, camera_id)
    if seg:
        conn.execute("UPDATE segments SET state='空洞' WHERE id=?", (seg["id"],))
        conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
        result = "在写片段变成空洞，索引仍未提交"
        seg_id = seg["id"]
    else:
        result = "没有在写片段"
        seg_id = None
    cur = conn.execute(
        "INSERT INTO power_cuts(camera_id, segment_id, result, at) VALUES (?,?,?,?)",
        (camera_id, seg_id, result, now_iso()),
    )
    return row_dict(conn.execute("SELECT * FROM power_cuts WHERE id=?", (cur.lastrowid,)).fetchone())


def ring_face(conn, camera_id: int):
    card = card_for(conn, camera_id)
    segs = conn.execute(
        """SELECT * FROM segments
           WHERE camera_id=? AND state IN ('写入中','已封口','空洞')
           ORDER BY id DESC""",
        (camera_id,),
    ).fetchall()
    by_slot = {}
    for s in segs:
        by_slot.setdefault(int(s["slot_no"]), s)
    slots = []
    for n in range(int(card["slot_count"])):
        s = by_slot.get(n)
        slots.append(
            {
                "slot_no": n,
                "state": s["state"] if s else "空",
                "seq": s["seq"] if s else None,
                "frames": s["frames"] if s else 0,
                "index_state": s["index_state"] if s else None,
                "segment_id": s["id"] if s else None,
                "ingest_camera_id": s["ingest_camera_id"] if s else None,
            }
        )
    return {
        "camera": row_dict(camera(conn, camera_id)),
        "card": row_dict(card),
        "rules": row_dict(rules(conn)),
        "slots": slots,
    }
