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

/** What is used of a camera of three.js: two matrices of 16 numbers, column by column. */
export interface Camera {
  matrixWorldInverse: { elements: ArrayLike<number> };
  projectionMatrix: { elements: ArrayLike<number> };
}

/** Where a point of the scene lies in a view of this size, and how many px one unit has there; null for
 *  what is behind the camera. The method of the library does the same, one object per call. */
export function onScreen(camera: Camera, width: number, height: number, x: number, y: number, z: number) {
  const v = camera.matrixWorldInverse.elements;
  const lens = camera.projectionMatrix.elements;
  const depth = -(v[2] * x + v[6] * y + v[10] * z + v[14]);
  if (depth <= 0) return null;
  return {
    x: (width / 2) * (1 + (lens[0] * (v[0] * x + v[4] * y + v[8] * z + v[12])) / depth),
    y: (height / 2) * (1 - (lens[5] * (v[1] * x + v[5] * y + v[9] * z + v[13])) / depth),
    unit: (height / 2) * (lens[5] / depth),
  };
}

const SIZE = 11; // px on screen, at every zoom level
const MOST = 40; // more hide a large graph behind its names; who zooms in gets those of the others
const widths = new Map<string, number>();

/** Draws the names below their dots, the first ones first, and leaves out those that would cover
 *  another. An edge in the colour of the background keeps a name readable where it crosses a dot. */
export function drawNames(
  ctx: CanvasRenderingContext2D,
  scale: number,
  dots: NamedDot[],
  family: string,
  edge: string,
) {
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
    ctx.strokeStyle = edge;
    ctx.strokeText(name, x!, boxes[i].top);
    ctx.fillStyle = color;
    ctx.fillText(name, x!, boxes[i].top);
  });
}
