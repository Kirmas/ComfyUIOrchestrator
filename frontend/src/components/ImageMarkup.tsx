import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useT } from "../i18n";
import { cx } from "../utils";

/** Drawing on top of a picture to show an agent what to fix: pen, arrow, text.
 *
 * Not paintMask.tsx on purpose: a mask is a bilevel bitmap a node consumes,
 * this is a list of coloured shapes flattened into a copy of the picture. The
 * original is never touched -- the result goes out as a new image.
 *
 * Shapes are kept in the picture's own pixels, so zooming never blurs them and
 * the exported copy has the full resolution. One finger draws, two fingers
 * move and zoom.
 */
type Point = { x: number; y: number };
type Tool = "pen" | "arrow" | "text";
type Shape =
  | { kind: "pen"; color: string; width: number; points: Point[] }
  | { kind: "arrow"; color: string; width: number; from: Point; to: Point }
  | { kind: "text"; color: string; size: number; at: Point; text: string };

const COLORS = ["#ff3b30", "#ffd60a", "#30d158", "#0a84ff", "#ffffff", "#000000"];
const MAX_ZOOM = 12;

function paint(ctx: CanvasRenderingContext2D, shape: Shape) {
  ctx.strokeStyle = ctx.fillStyle = shape.color;
  ctx.lineCap = ctx.lineJoin = "round";
  if (shape.kind === "pen") {
    ctx.lineWidth = shape.width;
    ctx.beginPath();
    shape.points.forEach((p, i) => (i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y)));
    // A tap is one point; without this a dot would draw nothing.
    if (shape.points.length === 1) ctx.lineTo(shape.points[0].x + 0.01, shape.points[0].y);
    ctx.stroke();
  } else if (shape.kind === "arrow") {
    const { from, to, width } = shape;
    const angle = Math.atan2(to.y - from.y, to.x - from.x);
    const head = Math.min(width * 4.5, Math.hypot(to.x - from.x, to.y - from.y) * 0.6);
    ctx.lineWidth = width;
    ctx.beginPath();
    ctx.moveTo(from.x, from.y);
    ctx.lineTo(to.x, to.y);
    for (const side of [-1, 1]) {
      ctx.moveTo(to.x, to.y);
      ctx.lineTo(to.x - head * Math.cos(angle + side * 0.5), to.y - head * Math.sin(angle + side * 0.5));
    }
    ctx.stroke();
  } else {
    ctx.font = `600 ${shape.size}px sans-serif`;
    ctx.textBaseline = "middle";
    // An outline keeps the label readable on any background.
    ctx.lineWidth = shape.size / 6;
    ctx.strokeStyle = shape.color === "#000000" ? "#ffffff" : "#000000";
    ctx.strokeText(shape.text, shape.at.x, shape.at.y);
    ctx.fillText(shape.text, shape.at.x, shape.at.y);
  }
}

export function ImageMarkup({
  url,
  name = "markup",
  allowPlain = false,
  onDone,
  onClose,
}: {
  url: string;
  name?: string;
  /** The picture is worth sending even with nothing drawn on it (a fresh still). */
  allowPlain?: boolean;
  onDone: (file: File) => void | Promise<void>;
  onClose: () => void;
}) {
  const t = useT();
  const stageRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const [image, setImage] = useState<ImageBitmap | null>(null);
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [shapes, setShapes] = useState<Shape[]>([]);
  const [tool, setTool] = useState<Tool>("pen");
  const [color, setColor] = useState(COLORS[0]);
  const [thickness, setThickness] = useState(2);
  // Screen position = picture position * scale + offset.
  const view = useRef({ scale: 1, x: 0, y: 0, fit: 1 });
  const draft = useRef<Shape | null>(null);
  const pointers = useRef(new Map<number, Point>());
  const pinch = useRef<{ distance: number; middle: Point } | null>(null);
  const shapesRef = useRef(shapes);
  shapesRef.current = shapes;

  useEffect(() => {
    let gone = false;
    setImage(null);
    setFailed(false);
    // As a blob, not an <img>: the canvas must stay exportable.
    fetch(url)
      .then((r) => (r.ok ? r.blob() : Promise.reject(new Error(String(r.status)))))
      .then((b) => createImageBitmap(b))
      .then((bitmap) => (gone ? bitmap.close() : setImage(bitmap)))
      .catch(() => !gone && setFailed(true));
    return () => {
      gone = true;
    };
  }, [url]);

  const draw = () => {
    const canvas = canvasRef.current;
    const ctx = canvas?.getContext("2d");
    if (!canvas || !ctx || !image) return;
    const dpr = window.devicePixelRatio || 1;
    const { scale, x, y } = view.current;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.setTransform(scale * dpr, 0, 0, scale * dpr, x * dpr, y * dpr);
    ctx.drawImage(image, 0, 0);
    shapesRef.current.forEach((s) => paint(ctx, s));
    if (draft.current) paint(ctx, draft.current);
  };
  const drawRef = useRef(draw);
  drawRef.current = draw;

  useEffect(() => {
    const stage = stageRef.current;
    const canvas = canvasRef.current;
    if (!stage || !canvas || !image) return;
    const fit = () => {
      const { width, height } = stage.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      const scale = Math.min(width / image.width, height / image.height);
      view.current = { scale, fit: scale, x: (width - image.width * scale) / 2, y: (height - image.height * scale) / 2 };
      drawRef.current();
    };
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(stage);
    return () => observer.disconnect();
  }, [image]);

  useEffect(() => drawRef.current(), [shapes]);

  const local = (e: { clientX: number; clientY: number }): Point => {
    const box = canvasRef.current!.getBoundingClientRect();
    return { x: e.clientX - box.left, y: e.clientY - box.top };
  };
  const toImage = (p: Point): Point => ({
    x: (p.x - view.current.x) / view.current.scale,
    y: (p.y - view.current.y) / view.current.scale,
  });
  const zoomAt = (p: Point, factor: number) => {
    const v = view.current;
    const scale = Math.min(v.fit * MAX_ZOOM, Math.max(v.fit * 0.5, v.scale * factor));
    v.x = p.x - ((p.x - v.x) * scale) / v.scale;
    v.y = p.y - ((p.y - v.y) * scale) / v.scale;
    v.scale = scale;
  };

  // Sizes follow the whole picture, not the zoom, so a mark looks the same
  // whether it was drawn zoomed in or out.
  const unit = image ? Math.max(image.width, image.height) / 400 : 1;

  const onPointerDown = (e: React.PointerEvent) => {
    if (!image || (e.pointerType === "mouse" && e.button !== 0)) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    const p = local(e);
    pointers.current.set(e.pointerId, p);
    if (pointers.current.size > 1) {
      draft.current = null; // the second finger turned it into a zoom
      pinch.current = null;
      drawRef.current();
      return;
    }
    const at = toImage(p);
    if (tool === "text") return;
    draft.current =
      tool === "pen"
        ? { kind: "pen", color, width: thickness * unit, points: [at] }
        : { kind: "arrow", color, width: thickness * unit, from: at, to: at };
    drawRef.current();
  };

  const onPointerMove = (e: React.PointerEvent) => {
    if (!pointers.current.has(e.pointerId)) return;
    pointers.current.set(e.pointerId, local(e));
    if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()];
      const now = { distance: Math.hypot(a.x - b.x, a.y - b.y), middle: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 } };
      if (pinch.current) {
        view.current.x += now.middle.x - pinch.current.middle.x;
        view.current.y += now.middle.y - pinch.current.middle.y;
        zoomAt(now.middle, now.distance / Math.max(1, pinch.current.distance));
      }
      pinch.current = now;
    } else if (draft.current?.kind === "pen") {
      draft.current.points.push(toImage(local(e)));
    } else if (draft.current?.kind === "arrow") {
      draft.current.to = toImage(local(e));
    } else return;
    drawRef.current();
  };

  const onPointerUp = (e: React.PointerEvent) => {
    const wasPinch = pinch.current !== null || pointers.current.size > 1;
    if (!pointers.current.delete(e.pointerId)) return;
    if (pointers.current.size === 0) pinch.current = null;
    if (wasPinch || e.type === "pointercancel") {
      draft.current = null;
      drawRef.current();
      return;
    }
    if (tool === "text") {
      const at = toImage(local(e));
      const text = window.prompt(t("markup.textPrompt"))?.trim();
      if (text) setShapes((s) => [...s, { kind: "text", color, size: (8 + thickness * 4) * unit, at, text }]);
      return;
    }
    const shape = draft.current;
    draft.current = null;
    if (!shape) return;
    const tiny = shape.kind === "arrow" && Math.hypot(shape.to.x - shape.from.x, shape.to.y - shape.from.y) < unit * 2;
    if (tiny) drawRef.current();
    else setShapes((s) => [...s, shape]);
  };

  const close = () => {
    if (!shapes.length || window.confirm(t("markup.confirmClose"))) onClose();
  };

  const save = async () => {
    if (!image) return;
    setSaving(true);
    try {
      const out = document.createElement("canvas");
      out.width = image.width;
      out.height = image.height;
      const ctx = out.getContext("2d")!;
      ctx.drawImage(image, 0, 0);
      shapes.forEach((s) => paint(ctx, s));
      const blob = await new Promise<Blob | null>((ok) => out.toBlob(ok, "image/png"));
      if (!blob) throw new Error(t("markup.failed"));
      await onDone(new File([blob], `${name.replace(/\.[^.]+$/, "")}-markup.png`, { type: "image/png" }));
      onClose();
    } catch (e) {
      window.alert(e instanceof Error ? e.message : String(e));
      setSaving(false);
    }
  };

  const tools: [Tool, string, string][] = [
    ["pen", "✏️", t("markup.pen")],
    ["arrow", "↗", t("markup.arrow")],
    ["text", "T", t("markup.text")],
  ];

  return createPortal(
    <div className="image-modal-backdrop markup" onClick={(e) => e.stopPropagation()}>
      <div className="markup-bar">
        {tools.map(([id, icon, label]) => (
          <button key={id} type="button" title={label} aria-label={label} className={cx(tool === id && "active")} onClick={() => setTool(id)}>
            {icon}
          </button>
        ))}
        {COLORS.map((c) => (
          <button
            key={c}
            type="button"
            aria-label={c}
            className={cx("markup-color", color === c && "active")}
            style={{ background: c }}
            onClick={() => setColor(c)}
          />
        ))}
        <input
          type="range"
          min={1}
          max={6}
          value={thickness}
          onChange={(e) => setThickness(Number(e.target.value))}
          title={t("markup.thickness")}
          aria-label={t("markup.thickness")}
        />
      </div>
      <div ref={stageRef} className="markup-stage">
        {failed ? (
          <div className="error-text">{t("markup.loadFailed")}</div>
        ) : (
          <canvas
            ref={canvasRef}
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerCancel={onPointerUp}
            onWheel={(e) => {
              zoomAt(local(e), Math.exp(-e.deltaY * 0.0015));
              drawRef.current();
            }}
          />
        )}
      </div>
      <div className="markup-bar">
        <button type="button" onClick={() => setShapes((s) => s.slice(0, -1))} disabled={!shapes.length}>
          ↶ {t("markup.undo")}
        </button>
        <button type="button" onClick={close}>
          {t("common.close")}
        </button>
        <button type="button" className="primary" onClick={save} disabled={!image || saving || (!shapes.length && !allowPlain)}>
          {t("markup.attach")}
        </button>
      </div>
    </div>,
    document.body,
  );
}
