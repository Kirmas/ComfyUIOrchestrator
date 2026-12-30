import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { bridgeApi } from "../api/endpoints";
import { useT } from "../i18n";
import type { BridgeClient } from "../types";
import { cx } from "../utils";
import { blenderKey, wheelNotches } from "../blenderInput";
import { ImageMarkup } from "./ImageMarkup";

/** The Blender viewport (or a screenshot of Unreal, or of any window) from the person's own PC, on
 * whatever screen they have at hand, to show an agent what to fix.
 *
 * Blender: a live picture. It is the PC that draws, so the scene can be as
 * heavy as that PC manages; picking here selects in Blender for real. Unreal:
 * a screenshot of the
 * viewport or of any open editor window, on request; the live picture is Epic's
 * Pixel Streaming player, shown in a frame.
 *
 * Both end the same way: a still, drawn on, plus a text saying what was picked
 * and from where, handed to the chat. Protocol: core/bridge.py.
 */
interface ViewState {
  error: string | null;
  file?: string;
  object?: string | null;
  mode?: string;
  modes?: string[];
  select_mode?: string[];
  shading?: string;
  xray?: boolean;
  overlays?: boolean;
  frame?: number;
  frame_start?: number;
  frame_end?: number;
  cycles?: boolean;
  selection?: string;
  /** The mouse settings of that Blender. */
  select_mouse?: "LEFT" | "RIGHT";
  emulate_mmb?: boolean;
  /** Something is being moved / rotated / scaled and follows the mouse. */
  transform?: { kind: "G" | "R" | "S"; axis: string; value: string } | null;
}

/** A mouse button held down, by Blender's own rules. */
interface MouseDrag {
  kind: "nav" | "snap" | "select" | "lasso" | "menu" | "none";
  from: Point;
  client: Point;
  last: Point;
  moved: boolean;
  shift: boolean;
  ctrl: boolean;
  alt: boolean;
}

type Point = [number, number];
type Finger = "turn" | "pick" | "lasso";
type How = "set" | "add" | "sub";

const LIVE = 0;
const DRAG_SIZE = 800;
const REST_SIZE = 1600;
const REST_AFTER_MS = 350;
const TAP_PX = 8;
const MOUSE_DRAG_PX = 3;
/** Alt + middle button dragged to a side. */
const SNAP = { up: "TOP", down: "BOTTOM", right: "RIGHT", left: "LEFT" };
const STREAM_PORT_KEY = "comfy-orchestrator:pixelStreamingPort";

export function LiveView({
  client,
  onAttach,
  onClose,
}: {
  client: BridgeClient;
  onAttach: (file: File, note: string) => void | Promise<void>;
  onClose: () => void;
}) {
  const t = useT();
  const live = client.features.includes("live");
  const input = client.features.includes("input");
  const canAutoStream = client.app === "unreal" && client.features.includes("stream");
  const [hasMouse] = useState(() => window.matchMedia("(any-pointer: fine)").matches);
  // A mouse acts as in Blender itself; a touchpad without a middle button may prefer the buttons below.
  const [likeBlender, setLikeBlender] = useState(input && hasMouse);
  const [state, setState] = useState<ViewState | null>(null);
  const [status, setStatus] = useState<string | null>(t("liveView.connecting"));
  const [note, setNote] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [picture, setPicture] = useState<string | null>(null);
  const [still, setStill] = useState<{ url: string; text: string } | null>(null);
  const [waiting, setWaiting] = useState(false);
  const [stream, setStream] = useState(false);
  const [streamPort, setStreamPort] = useState(() => localStorage.getItem(STREAM_PORT_KEY) || "80");
  const [streamMode, setStreamMode] = useState<"full" | "level">("full");
  const [streamStarting, setStreamStarting] = useState(false);
  const wantStream = useRef(false);
  const [windows, setWindows] = useState<string[]>([]);
  const [finger, setFinger] = useState<Finger>("turn");
  const [how, setHow] = useState<How>("set");
  const [lasso, setLasso] = useState<Point[]>([]);
  const ws = useRef<WebSocket | null>(null);
  const context = useRef<unknown>(null);
  const imgRef = useRef<HTMLImageElement>(null);
  const pointers = useRef(new Map<number, Point>());
  const start = useRef<Point | null>(null);
  const moved = useRef(false);
  const multi = useRef(false);
  const rest = useRef<ReturnType<typeof setTimeout>>();
  const stage = useRef<HTMLDivElement>(null);
  const mouse = useRef<MouseDrag | null>(null);
  const cursor = useRef<Point>([0.5, 0.5]);
  const transforming = useRef(false);
  const wheel = useRef(0);
  const ctrlDown = useRef(false);
  const nav = useRef<{ x: number; y: number; px: number; py: number } | null>(null);
  const hover = useRef<{ x: number; y: number; shift: boolean } | null>(null);
  const pending = useRef({ dx: 0, dy: 0, mx: 0, my: 0, zoom: 1, scheduled: false });

  const send = (op: string, args: object = {}) => {
    if (ws.current?.readyState === WebSocket.OPEN) ws.current.send(JSON.stringify({ op, ...args }));
  };

  useEffect(() => {
    const socket = new WebSocket(bridgeApi.viewUrl(client.id));
    socket.binaryType = "arraybuffer";
    ws.current = socket;
    let current: string | null = null;
    let gone = false;
    socket.onopen = () => {
      setStatus(null);
      send("start", { size: REST_SIZE });
      if (live && !input && hasMouse) setNote(t("liveView.updatePlugin"));
    };
    socket.onmessage = (e) => {
      if (typeof e.data === "string") {
        const msg = JSON.parse(e.data);
        if (msg.op === "state") {
          setState(msg);
          transforming.current = Boolean(msg.transform);
        } else if (msg.op === "unsupported") setNote(t("liveView.unsupported", { name: msg.name }));
        else if (msg.op === "windows") setWindows(msg.windows ?? []);
        else if (msg.op === "context") context.current = msg.context;
        else if (msg.op === "note") setNote(`✓ ${msg.message}`);
        else if (msg.op === "stream") {
          if (msg.port) setStreamPort(String(msg.port));
          if (msg.mode === "full" || msg.mode === "level") setStreamMode(msg.mode);
          if (msg.active) {
            if (wantStream.current) {
              setStreamStarting(false);
              setStream(true);
            }
          } else {
            setStreamStarting(false);
            if (!wantStream.current) setStream(false);
          }
        } else if (msg.op === "error") {
          setWaiting(false);
          setStreamStarting(false);
          wantStream.current = false;
          setNote(msg.message);
        }
        return;
      }
      const kind = new Uint8Array(e.data, 0, 1)[0];
      const url = URL.createObjectURL(new Blob([new Uint8Array(e.data, 1)], { type: kind === LIVE ? "image/jpeg" : "" }));
      if (kind === LIVE) {
        if (current) URL.revokeObjectURL(current);
        current = url;
        setPicture(url);
        // Asking only once this one is here is what keeps a slow link from
        // piling up old frames.
        send("frame");
      } else {
        setWaiting(false);
        setStill({ url, text: describe(client, context.current) });
      }
    };
    socket.onclose = (e) => !gone && setStatus(e.reason || t("liveView.lost"));
    // Tells the PC somebody is still looking.
    const alive = setInterval(() => send("quality"), 10000);
    return () => {
      gone = true;
      clearInterval(alive);
      clearTimeout(rest.current);
      socket.close();
      if (current) URL.revokeObjectURL(current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client.id, attempt]);

  useEffect(() => {
    if (!note) return;
    const id = setTimeout(() => setNote(null), 4000);
    return () => clearTimeout(id);
  }, [note]);

  useEffect(() => () => void (still && URL.revokeObjectURL(still.url)), [still]);

  // Pointer events come faster than frames: send the sum once per screen refresh.
  const flush = () => {
    const p = pending.current;
    p.scheduled = false;
    if (p.dx || p.dy) send("orbit", { dx: p.dx, dy: p.dy });
    if (p.mx || p.my || p.zoom !== 1) send("move", { dx: p.mx, dy: p.my, zoom: p.zoom });
    if (nav.current) send("nav", nav.current);
    if (hover.current && transforming.current) send("hover", hover.current);
    nav.current = hover.current = null;
    Object.assign(p, { dx: 0, dy: 0, mx: 0, my: 0, zoom: 1 });
  };
  const schedule = () => {
    if (!pending.current.scheduled) {
      pending.current.scheduled = true;
      requestAnimationFrame(flush);
      if (!rest.current) send("quality", { size: DRAG_SIZE, quality: 60 });
      clearTimeout(rest.current);
      rest.current = setTimeout(() => {
        rest.current = undefined;
        send("quality", { size: REST_SIZE, quality: 82 });
      }, REST_AFTER_MS);
    }
  };

  /** Position inside the picture, 0..1. */
  const at = (e: { clientX: number; clientY: number }): Point => {
    const box = imgRef.current!.getBoundingClientRect();
    return [(e.clientX - box.left) / box.width, (e.clientY - box.top) / box.height];
  };

  const mouseDown = (e: React.PointerEvent) => {
    const from = at(e);
    const [x, y] = from;
    const { shiftKey: shift, ctrlKey: ctrl, altKey: alt } = e;
    const drag: MouseDrag = { kind: "none", from, client: [e.clientX, e.clientY], last: [e.clientX, e.clientY], moved: false, shift, ctrl, alt };
    mouse.current = drag;
    if (transforming.current) {
      flush();
      if (e.button !== 1) {
        send(e.button === 0 ? "confirm" : "cancel");
        transforming.current = false;
      }
      return;
    }
    const emulated = e.button === 0 && alt && state?.emulate_mmb;
    if (e.button === 1 || emulated) {
      if (alt && !emulated) drag.kind = "snap";
      else {
        drag.kind = "nav";
        send("nav_start", { kind: ctrl ? "zoom" : shift ? "pan" : "orbit", x, y });
      }
    } else if (e.button === (state?.select_mouse === "RIGHT" ? 2 : 0)) drag.kind = "select";
    else if (e.button === 0 || shift && !ctrl) send("cursor", { x, y });
    else if (e.button === 2) drag.kind = ctrl ? "lasso" : "menu";
  };

  const mouseMove = (e: React.PointerEvent) => {
    const now = at(e);
    cursor.current = now;
    const [x, y] = now;
    if (transforming.current) {
      hover.current = { x, y, shift: e.shiftKey };
      return schedule();
    }
    const drag = mouse.current;
    if (!drag) return;
    const was = drag.last;
    drag.last = [e.clientX, e.clientY];
    const [gx, gy] = [e.clientX - drag.client[0], e.clientY - drag.client[1]];
    drag.moved ||= Math.hypot(gx, gy) > MOUSE_DRAG_PX;
    if (drag.kind === "nav") {
      nav.current = { x, y, px: (nav.current?.px ?? 0) + e.clientX - was[0], py: (nav.current?.py ?? 0) + e.clientY - was[1] };
      schedule();
    } else if (drag.kind === "snap" && drag.moved) {
      drag.kind = "none";
      send("snap", { axis: Math.abs(gx) > Math.abs(gy) ? (gx > 0 ? SNAP.right : SNAP.left) : gy < 0 ? SNAP.up : SNAP.down });
    } else if (drag.kind === "select" && drag.moved) setLasso([drag.from, [x, drag.from[1]], now, [drag.from[0], y]]);
    else if (drag.kind === "lasso") setLasso((l) => [...(l.length ? l : [drag.from]), now]);
  };

  const mouseUp = (e: React.PointerEvent) => {
    const drag = mouse.current;
    mouse.current = null;
    setLasso([]);
    if (!drag) return;
    const [x, y] = at(e);
    const { shift, ctrl, alt } = drag;
    if (drag.kind === "nav") {
      flush();
      send("nav_end");
    }
    if (e.type !== "pointerup") return;
    if (drag.kind === "select" && drag.moved) send("box", { points: [drag.from, [x, y]], shift, ctrl });
    else if (drag.kind === "select") send("click", { x, y, shift, ctrl, alt });
    else if (drag.kind === "lasso" && lasso.length > 5) send("lasso", { points: lasso, how: shift ? "sub" : "add" });
    else if (drag.kind === "snap") send("center", { x, y });
    else if (drag.kind === "menu" && !drag.moved) setNote(t("liveView.noMenu"));
  };

  const byMouse = (e: React.PointerEvent) => input && likeBlender && e.pointerType === "mouse";

  const onWheel = (e: WheelEvent) => {
    if (!live) return;
    e.preventDefault();
    const pinch = e.ctrlKey && !ctrlDown.current; // how a browser reports two fingers on a touchpad
    if (!input || !imgRef.current || pinch) return send("move", { zoom: Math.exp(-e.deltaY * (pinch ? 0.01 : 0.0015)) });
    const [notches, left] = wheelNotches(e, wheel.current);
    wheel.current = left;
    const [x, y] = at(e);
    for (let i = 0; i < Math.abs(notches); i++) {
      send("wheel", { up: notches < 0, shift: e.shiftKey, ctrl: e.ctrlKey, alt: e.altKey, x, y });
    }
  };

  const onKey = (e: KeyboardEvent) => {
    ctrlDown.current = e.ctrlKey;
    const target = e.target as HTMLElement;
    if (target.matches?.("input:not([type=range]), textarea, select")) return;
    if (e.key === "Alt") e.preventDefault(); // else the browser's own menu takes the keyboard
    const key = blenderKey(e);
    if (!key) return;
    e.preventDefault();
    e.stopPropagation();
    if (e.type !== "keydown") return;
    target.blur?.();
    const [x, y] = cursor.current;
    flush();
    send("key", { key, shift: e.shiftKey, ctrl: e.ctrlKey, alt: e.altKey, x, y });
  };

  // The handlers of this very render, for listeners React can't attach itself
  // (a wheel one that may stop the page's own scrolling, keys of the whole window).
  const handlers = useRef({ onWheel, onKey });
  handlers.current = { onWheel, onKey };

  useEffect(() => {
    const el = stage.current;
    const turn = (e: WheelEvent) => handlers.current.onWheel(e);
    el?.addEventListener("wheel", turn, { passive: false });
    return () => el?.removeEventListener("wheel", turn);
  }, []);

  const keys = input && !still && !status;
  useEffect(() => {
    if (!keys) return;
    const press = (e: KeyboardEvent) => handlers.current.onKey(e);
    window.addEventListener("keydown", press, true);
    window.addEventListener("keyup", press, true);
    return () => {
      window.removeEventListener("keydown", press, true);
      window.removeEventListener("keyup", press, true);
    };
  }, [keys]);

  const down = (e: React.PointerEvent) => {
    if (!imgRef.current || !live) return;
    (document.activeElement as HTMLElement | null)?.blur?.();
    e.currentTarget.setPointerCapture(e.pointerId);
    if (byMouse(e)) return mouseDown(e);
    pointers.current.set(e.pointerId, at(e));
    if (pointers.current.size === 1) {
      start.current = [e.clientX, e.clientY];
      moved.current = multi.current = false;
      if (finger === "lasso") setLasso([at(e)]);
    } else {
      multi.current = true;
      setLasso([]);
    }
  };

  const move = (e: React.PointerEvent) => {
    if (imgRef.current && byMouse(e)) return mouseMove(e);
    const before = pointers.current.get(e.pointerId);
    if (!before) return;
    const now = at(e);
    if (start.current && Math.hypot(e.clientX - start.current[0], e.clientY - start.current[1]) > TAP_PX) moved.current = true;
    const p = pending.current;
    if (pointers.current.size === 2) {
      const other = [...pointers.current.entries()].find(([id]) => id !== e.pointerId)![1];
      const box = imgRef.current!.getBoundingClientRect();
      const span = (a: Point) => Math.hypot((a[0] - other[0]) * box.width, (a[1] - other[1]) * box.height);
      p.zoom *= span(now) / Math.max(1, span(before));
      p.mx += (now[0] - before[0]) / 2;
      p.my += (now[1] - before[1]) / 2;
      schedule();
    } else if (finger === "lasso" && !multi.current) {
      setLasso((l) => [...l, now]);
    } else if (moved.current && !multi.current) {
      p.dx += now[0] - before[0];
      p.dy += now[1] - before[1];
      schedule();
    }
    pointers.current.set(e.pointerId, now);
  };

  const up = (e: React.PointerEvent) => {
    if (mouse.current) return mouseUp(e);
    if (!pointers.current.delete(e.pointerId) || pointers.current.size) return;
    if (e.type === "pointerup" && !multi.current) {
      const [x, y] = at(e);
      if (finger === "lasso" && lasso.length > 5) send("lasso", { points: lasso, how });
      else if (finger !== "turn" && !moved.current) send("pick", { x, y, how });
    }
    setLasso([]);
  };

  const freeze = (args: object = {}) => {
    setWaiting(true);
    send("still", args);
  };

  const startStream = (mode: "full" | "level") => {
    wantStream.current = true;
    setStreamMode(mode);
    setStreamStarting(true);
    send("stream_start", { mode });
  };

  const stopStream = () => {
    wantStream.current = false;
    setStreamStarting(false);
    setStream(false);
    if (canAutoStream) send("stream_stop");
  };

  const attach = async (file: File) => {
    await onAttach(file, still?.text ?? "");
    onClose();
  };

  const use = (tool: Finger) => {
    setFinger(tool);
    setLikeBlender(false);
  };

  const mode = state?.mode ?? "OBJECT";
  const toggle = (on: boolean | undefined, label: string, onClick: () => void, title?: string) => (
    <button type="button" className={cx(on && "active")} title={title} onClick={onClick}>
      {label}
    </button>
  );

  return createPortal(
    <div className="image-modal-backdrop live-view" onClick={(e) => e.stopPropagation()}>
      <div className="live-view-bar">
        <strong>{appName(client, t)}</strong>
        <span className="live-view-title">{[state?.file, state?.object, state?.selection].filter(Boolean).join(" · ")}</span>
        <button type="button" onClick={onClose} aria-label={t("common.close")}>
          ×
        </button>
      </div>
      {live && (
        <div className="live-view-bar scroll">
          <select value={mode} aria-label={t("liveView.mode")} onChange={(e) => { send("mode", { value: e.target.value }); e.target.blur(); }}>
            {(state?.modes ?? ["OBJECT"]).concat(state?.modes?.includes(mode) === false ? [mode] : []).map((m) => (
              <option key={m} value={m}>
                {t(`liveView.mode.${m}` as Parameters<typeof t>[0])}
              </option>
            ))}
          </select>
          {(["VERT", "EDGE", "FACE"] as const).map((m) => (
            <span key={m}>
              {toggle(mode === "EDIT" && state?.select_mode?.includes(m), t(`liveView.${m}`), () => send("select_mode", { value: m }))}
            </span>
          ))}
          <select value={state?.shading ?? "SOLID"} aria-label={t("liveView.shading")} onChange={(e) => { send("shading", { value: e.target.value }); e.target.blur(); }}>
            {(["WIREFRAME", "SOLID", "MATERIAL", "RENDERED"] as const).map((s) => (
              <option key={s} value={s}>
                {t(`liveView.shading.${s}`)}
              </option>
            ))}
          </select>
          {toggle(state?.xray, t("liveView.xray"), () => send("xray", { value: !state?.xray }), t("liveView.xrayTitle"))}
          {toggle(state?.overlays, t("liveView.overlays"), () => send("overlays", { value: !state?.overlays }))}
          {(["FRONT", "RIGHT", "BACK", "TOP"] as const).map((a) => (
            <button key={a} type="button" onClick={() => send("axis", { axis: a })}>
              {t(`liveView.axis.${a}`)}
            </button>
          ))}
        </div>
      )}
      <div ref={stage} className="live-view-stage" onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up}
        onMouseDown={(e) => live && e.button === 1 && e.preventDefault()} onContextMenu={(e) => live && e.preventDefault()}>
        {status && (
          <div className="live-view-message">
            {status}{" "}
            <button type="button" onClick={() => { setStatus(t("liveView.connecting")); setAttempt((n) => n + 1); }}>
              {t("liveView.retry")}
            </button>
          </div>
        )}
        {picture && !status && (
          <div className="live-view-picture">
            <img ref={imgRef} src={picture} alt="" draggable={false} />
            {lasso.length > 1 && (
              <svg viewBox="0 0 1 1" preserveAspectRatio="none">
                <polygon points={lasso.map((p) => p.join(",")).join(" ")} />
              </svg>
            )}
          </div>
        )}
        {stream && !status && (
          // Epic's own player page, served by the editor on that PC.
          <iframe
            className="live-view-stream"
            title="Pixel Streaming"
            src={`http://${client.host}:${streamPort}/?AutoConnect=true&AutoPlayVideo=true&StartVideoMuted=true&HoveringMouse=true`}
            allow="autoplay; fullscreen; pointer-lock"
          />
        )}
        {!live && !status && !stream && (
          <div className="live-view-message">
            <p>{t(client.app === "pc" ? "liveView.pcHint" : "liveView.unrealHint")}</p>
            <button type="button" className="primary" disabled={waiting} onClick={() => freeze()}>
              📷 {t(client.app === "pc" ? "liveView.screenShot" : "liveView.viewportShot")}
            </button>
            {windows.map((w) => (
              <button key={w} type="button" disabled={waiting} onClick={() => freeze({ window: w })}>
                🗔 {w}
              </button>
            ))}
            {client.app === "unreal" && client.host && (
              canAutoStream ? (
                <span className="live-view-stream-port">
                  <button type="button" className="primary" disabled={waiting || streamStarting} onClick={() => startStream("full")}>
                    ▶ {t("liveView.streamFull")}
                  </button>
                  <button type="button" disabled={waiting || streamStarting} onClick={() => startStream("level")}>
                    ▶ {t("liveView.streamLevel")}
                  </button>
                </span>
              ) : (
                <>
                  <p>{t("liveView.streamHint")}</p>
                  <span className="live-view-stream-port">
                    <button type="button" onClick={() => setStream(true)}>
                      ▶ {t("liveView.stream")}
                    </button>
                    <input
                      inputMode="numeric"
                      aria-label={t("liveView.streamPort")}
                      title={t("liveView.streamPort")}
                      value={streamPort}
                      onChange={(e) => {
                        const port = e.target.value.replace(/\D/g, "");
                        setStreamPort(port);
                        localStorage.setItem(STREAM_PORT_KEY, port);
                      }}
                    />
                  </span>
                </>
              )
            )}
          </div>
        )}
        {state?.transform && (
          <div className="live-view-note">
            {t(`liveView.transform.${state.transform.kind}`)} {state.transform.axis} {state.transform.value}
          </div>
        )}
        {!state?.transform && (note || state?.error || state?.cycles || waiting || streamStarting) && (
          <div className="live-view-note">
            {waiting ? t("liveView.waiting") : streamStarting ? t("liveView.streamStarting") : note ?? state?.error ?? t("liveView.cycles")}
          </div>
        )}
      </div>
      {live && (
        <>
          <div className="live-view-bar scroll">
            {input && hasMouse && toggle(likeBlender, `🖱 ${t("liveView.likeBlender")}`, () => setLikeBlender(true), t("liveView.likeBlenderTitle"))}
            {toggle(finger === "turn" && !likeBlender, `🖐 ${t("liveView.turn")}`, () => use("turn"))}
            {toggle(finger === "pick" && !likeBlender, `👆 ${t("liveView.pick")}`, () => use("pick"))}
            {toggle(finger === "lasso" && !likeBlender, `➰ ${t("liveView.lasso")}`, () => use("lasso"))}
            <span className="live-view-gap" />
            {(["set", "add", "sub"] as const).map((h) => (
              <span key={h}>{toggle(how === h, t(`liveView.how.${h}`), () => setHow(h))}</span>
            ))}
            <span className="live-view-gap" />
            {(["none", "all", "more", "less", "linked"] as const).map((v) => (
              <button key={v} type="button" onClick={() => send("select", { value: v })}>
                {t(`liveView.select.${v}`)}
              </button>
            ))}
            <button type="button" onClick={() => send("keep")} title={t("liveView.keepTitle")}>
              {t("liveView.keep")}
            </button>
          </div>
          <div className="live-view-bar">
            <button type="button" onClick={() => send("undo")} title={t("liveView.undo")}>
              ↶
            </button>
            <button type="button" onClick={() => send("redo")} title={t("liveView.redo")}>
              ↷
            </button>
            <button type="button" onClick={() => send("focus")} title={t("liveView.focus")} aria-label={t("liveView.focus")}>
              ⌖
            </button>
            {state?.frame != null && (
              <input
                type="range"
                aria-label={t("liveView.frame")}
                title={`${t("liveView.frame")} ${state.frame}`}
                min={state.frame_start}
                max={state.frame_end}
                value={state.frame}
                onChange={(e) => {
                  setState({ ...state, frame: Number(e.target.value) });
                  send("time", { frame: Number(e.target.value) });
                }}
              />
            )}
            <button type="button" className="primary" disabled={waiting || !picture} onClick={() => freeze()}>
              ⏸ {t("liveView.freeze")}
            </button>
          </div>
        </>
      )}
      {stream && (
        <div className="live-view-bar">
          <button type="button" onClick={stopStream}>
            ← {t("liveView.streamStop")}
          </button>
          {canAutoStream && (
            <>
              {toggle(streamMode === "full", t("liveView.streamFullShort"), () => startStream("full"))}
              {toggle(streamMode === "level", t("liveView.streamLevelShort"), () => startStream("level"))}
            </>
          )}
          <span className="live-view-title" />
          <button type="button" className="primary" disabled={waiting} onClick={() => freeze()}>
            📷 {t("liveView.viewportShot")}
          </button>
        </div>
      )}
      {still && <ImageMarkup url={still.url} name={client.app} allowPlain onDone={attach} onClose={() => setStill(null)} />}
    </div>,
    document.body,
  );
}

/** What the PC says about a picture goes to the agent under this line; the
 * page folds it away (splitPictureNotes), the person needs only the picture. */
const NOTE_MARK = "\n\n[From the person's PC] ";
const PREVIEW_NOTE_PREFIX = "[Preview snapshot] ";

export function withPictureNotes(text: string, notes: string[]): string {
  return (
    text +
    notes
      .map((n) => (n.startsWith(PREVIEW_NOTE_PREFIX) ? `\n\n${n}` : NOTE_MARK + n))
      .join("")
  );
}

export function splitPictureNotes(text: string): { text: string; notes: string[] } {
  const [own, ...notes] = text.split(/\n\n(?:\[From the person's PC\] |\[Preview snapshot\] )/);
  return { text: own, notes };
}

function appName(client: BridgeClient, t: ReturnType<typeof useT>): string {
  return { blender: "Blender", unreal: "Unreal", pc: t("liveView.pc") }[client.app];
}

function describe(client: BridgeClient, context: unknown): string {
  if (client.app === "pc") {
    const shown = (context as { window?: string } | null)?.window ?? "whole screen";
    return `A screenshot of "${client.name}" (${shown}); their drawing on it shows what they mean.`;
  }
  const app = client.app === "blender" ? "Blender" : "Unreal Editor";
  return (
    `A still of the ${app} viewport on "${client.name}" (their drawing on it shows what they mean). ` +
    `What was selected and the camera at that moment: ${JSON.stringify(context)}`
  );
}

/** "Show Blender / Unreal": a button that lists the connected apps able to do
 * it and opens the view. Nothing connected = says so when pressed. */
export function LiveViewButton({ onAttach, disabled }: { onAttach: (file: File, note: string) => void | Promise<void>; disabled?: boolean }) {
  const t = useT();
  const [clients, setClients] = useState<BridgeClient[] | null>(null);
  const [open, setOpen] = useState<BridgeClient | null>(null);
  const [error, setError] = useState<string | null>(null);

  const toggle = async () => {
    if (clients) return setClients(null);
    setError(null);
    try {
      const found = (await bridgeApi.clients()).filter((c) => c.features.includes("view"));
      if (found.length === 1) setOpen(found[0]);
      else setClients(found);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setClients([]);
    }
  };

  return (
    <span className="live-view-pick">
      <button type="button" className="agent-attach" disabled={disabled} title={t("liveView.open")} onClick={toggle}>
        🖥
      </button>
      {clients && (
        <span className="live-view-menu">
          {clients.length === 0 && (error ?? t("liveView.none"))}
          {clients.map((c) => (
            <button key={c.id} type="button" onClick={() => { setOpen(c); setClients(null); }}>
              {appName(c, t)} · {c.name}
            </button>
          ))}
        </span>
      )}
      {open && <LiveView client={open} onAttach={onAttach} onClose={() => setOpen(null)} />}
    </span>
  );
}
