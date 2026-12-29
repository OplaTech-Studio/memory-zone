export interface Box {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

/** A dot of a graph and its name, in the units of the graph. */
export interface NamedDot {
  name: string;
  x?: number;
  y?: number;
  radius: number;
  color: string;
  bold?: boolean;
}

const touch = (a: Box, b: Box) =>
  a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;

/** Which of these can be drawn: from the first on, each that touches none drawn before it, and at most
 *  `most` of them. So the order says what matters most. */
export function whichFit(boxes: Box[], most: number): boolean[] {
  const drawn: Box[] = [];
  return boxes.map((box) => {
    const fits = drawn.length < most && !drawn.some((other) => touch(other, box));
    if (fits) drawn.push(box);
    return fits;
  });
}

const SIZE = 11; // px on screen, at every zoom level
const MOST = 40; // more hide a large graph behind its names; who zooms in gets those of the others
const widths = new Map<string, number>();

/** Draws the names below their dots, the first ones first, and leaves out those that would cover
 *  another. A dark edge keeps a name readable where it crosses a dot. */
export function drawNames(ctx: CanvasRenderingContext2D, scale: number, dots: NamedDot[], family: string) {
  const view = ctx.getTransform().inverse();
  const { width, height } = ctx.canvas;
  const [from, to] = [view.transformPoint({ x: 0, y: 0 }), view.transformPoint({ x: width, y: height })];
  const seen = dots.filter(({ x, y }) => x! >= from.x && x! <= to.x && y! >= from.y && y! <= to.y);

  ctx.font = `500 ${SIZE}px ${family}`;
  const boxes = seen.map(({ name, x, y, radius }) => {
    const key = family + name;
    if (!widths.has(key)) widths.set(key, ctx.measureText(name).width);
    const half = (widths.get(key)! / 2 + 2) / scale;
    const top = y! + radius + 2 / scale;
    return { left: x! - half, top, right: x! + half, bottom: top + SIZE / scale };
  });

  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.lineJoin = "round";
  ctx.lineWidth = 3 / scale;
  whichFit(boxes, MOST).forEach((fits, i) => {
    if (!fits) return;
    const { name, x, color, bold } = seen[i];
    ctx.font = `${bold ? 600 : 500} ${SIZE / scale}px ${family}`;
    ctx.strokeStyle = "rgba(9,9,11,0.8)";
    ctx.strokeText(name, x!, boxes[i].top);
    ctx.fillStyle = color;
    ctx.fillText(name, x!, boxes[i].top);
  });
}
