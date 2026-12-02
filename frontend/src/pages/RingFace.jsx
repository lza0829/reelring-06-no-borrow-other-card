import React, { useEffect, useState } from "react";
import { api } from "../api";

function Dial({ face }) {
  const slots = face?.slots || [];
  return (
    <div className="dial-wrap">
      <div className="dial">
        <div className="dial-hub">
          {face.camera.name}
          <br />
          <span className={`tag tag-${face.camera.rec_state}`}>{face.camera.rec_state}</span>
        </div>
        {slots.map((s, i) => {
          const ang = (Math.PI * 2 * i) / slots.length - Math.PI / 2;
          const x = 130 + Math.cos(ang) * 108;
          const y = 130 + Math.sin(ang) * 108;
          return (
            <div key={s.slot_no} className="slot-chip" style={{ left: x, top: y }}>
              {s.slot_no} {s.state}
            </div>
          );
        })}
      </div>
      <table>
        <thead>
          <tr><th>槽</th><th>片段</th><th>帧</th><th>文件</th><th>索引</th></tr>
        </thead>
        <tbody>
          {slots.map((s) => (
            <tr key={s.slot_no}>
              <td className="mono">{s.slot_no}</td>
              <td className="mono">{s.seq ?? "—"}</td>
              <td>{s.frames}</td>
              <td><span className={`tag tag-${s.state}`}>{s.state}</span></td>
              <td>{s.index_state ? <span className={`tag tag-${s.index_state}`}>{s.index_state}</span> : "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function RingFace() {
  const [cams, setCams] = useState([]);
  const [faces, setFaces] = useState([]);
  const [err, setErr] = useState("");

  const load = async () => {
    try {
      const list = await api("/机位");
      setCams(list);
      const all = await Promise.all(list.map((c) => api(`/环面?camera_id=${c.id}`)));
      setFaces(all);
    } catch (e) {
      setErr(e.message);
    }
  };

  useEffect(() => { load(); }, []);

  return (
    <section className="sheet">
      <h2>环面</h2>
      {err && <p className="err">{err}</p>}
      <div className="dial-row">
        {faces.map((face) => (
          <div key={face.camera.id} className="dial-pane">
            <div className="dial-caption">
              <strong>{face.camera.name}</strong>
              <span> · {face.card.label} · 卡满策略 {face.rules.full_policy} · 每段 {face.rules.frames_per_seg} 帧</span>
            </div>
            <Dial face={face} />
          </div>
        ))}
      </div>
    </section>
  );
}
