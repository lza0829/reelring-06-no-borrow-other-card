import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Ingest() {
  const [cams, setCams] = useState([]);
  const [cid, setCid] = useState(1);
  const [last, setLast] = useState(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    api("/机位").then((rows) => {
      setCams(rows);
      if (rows[0]) setCid(rows[0].id);
    }).catch((e) => setErr(e.message));
  }, []);

  const push = async () => {
    setErr("");
    try {
      const seg = await api("/采集/送帧", { method: "POST", body: JSON.stringify({ camera_id: cid }) });
      setLast(seg);
    } catch (e) {
      setErr(e.message);
    }
  };

  const sender = cams.find((c) => c.id === cid);
  return (
    <section className="sheet">
      <h2>采集</h2>
      <div className="form-line">
        <select value={cid} onChange={(e) => setCid(Number(e.target.value))}>
          {cams.map((c) => (
            <option key={c.id} value={c.id}>{c.name} · {c.rec_state}</option>
          ))}
        </select>
        <button onClick={push}>送入一帧</button>
      </div>
      {err && <p className="err">{err}</p>}
      {last && (
        <div className="receipt">
          <p>
            采集回执：这一段落在
            <strong className="receipt-cam">{last.camera_name}</strong>
            （{last.card_label}）槽 <span className="mono">{last.slot_no}</span>
            {sender && last.camera_name !== sender.name && (
              <span className="receipt-note"> · 本卡满，改记到这里</span>
            )}
          </p>
          <p>
            片段 {last.seq} · 已写 {last.frames} 帧 ·
            <span className={`tag tag-${last.state}`}>{last.state}</span>
            <span className={`tag tag-${last.index_state}`}>{last.index_state}</span>
          </p>
        </div>
      )}
    </section>
  );
}
