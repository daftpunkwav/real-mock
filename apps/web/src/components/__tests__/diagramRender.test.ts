// @vitest-environment jsdom
/**
 * Render pipeline: the chart's labels must survive both mermaid's rendering and
 * the XSS pass, and the result must be sized by the wrapper rather than by
 * mermaid's own inline max-width.
 *
 * mermaid measures text through SVG layout APIs that jsdom does not implement,
 * so the polyfill below stands in for the browser's text metrics. Its exact
 * numbers do not matter — only that layout can run.
 */

import { beforeAll, describe, expect, it } from "vitest";

import { renderDiagramSvg } from "../diagramRender";

const CHART = `flowchart TB
    A["请求进入"] --> B["限流：单实例/租户配额"]
    B --> C{"熔断状态"}
    C -->|"OPEN"| D["直接降级，不重试"]
`;

/**
 * Budget for the engine's cold start, outside every test's own timeout.
 *
 * The first call pays mermaid's lazy ESM load: ~19 MB of engine chunks across
 * ~280 modules. That takes seconds on an idle machine and tens of seconds while
 * the whole suite runs in parallel (one isolated worker per test file), so the
 * load is hoisted into beforeAll: the tests below then only budget their own
 * render passes instead of failing on the engine's startup under load.
 */
const COLD_ENGINE_LOAD_TIMEOUT_MS = 120_000;

beforeAll(async () => {
  const prototype = window.SVGElement.prototype as unknown as Record<string, unknown>;
  prototype.getBBox = function getBBox(this: SVGElement) {
    const text = this.textContent ?? "";
    return { x: 0, y: 0, width: text.length * 8, height: 20 };
  };
  prototype.getComputedTextLength = function getComputedTextLength(this: SVGElement) {
    return (this.textContent ?? "").length * 8;
  };
  // Identical specifier as renderDiagramSvg's lazy import, so this is the same
  // module the render passes below reuse.
  await import("mermaid");
}, COLD_ENGINE_LOAD_TIMEOUT_MS);

describe("renderDiagramSvg", () => {
  it("keeps node and edge labels in the rendered output", async () => {
    const svg = await renderDiagramSvg({ chart: CHART, id: "diagram-labels", dark: false });

    // Labels must be real SVG text: htmlLabels would put them in a
    // <foreignObject>, which the XSS pass strips, leaving bare shapes.
    expect(svg).not.toContain("<foreignObject");
    expect(svg).toContain("<text");
    expect(svg).toContain("请求进入");
    // mermaid 13 wraps long CJK labels across <tspan> rows; the text content
    // must still be complete even though the source markup is no longer one run.
    const parsed = new DOMParser().parseFromString(svg, "image/svg+xml");
    expect(parsed.documentElement.textContent).toContain("限流：单实例/租户配额");
    expect(svg).toContain("OPEN");
  }, 30_000);

  it("leaves the rendered size to the wrapper", async () => {
    const svg = await renderDiagramSvg({ chart: CHART, id: "diagram-size", dark: false });
    const root = svg.slice(0, svg.indexOf(">") + 1);

    // mermaid emits width="100%" plus an inline max-width capping the diagram
    // at its natural size. Exactly one style attribute must remain: a duplicate
    // is dropped by the HTML parser and the original would keep winning.
    expect(root).toContain('style="display:block;width:100%;height:100%"');
    expect(root.match(/style="/g)).toHaveLength(1);
    expect(root).not.toContain("max-width");
    expect(root).not.toMatch(/\s(?:width|height)="/);
    expect(root).toContain("viewBox");
  }, 30_000);

  it("emits the dark palette for the dark theme", async () => {
    const light = await renderDiagramSvg({ chart: CHART, id: "diagram-light", dark: false });
    const dark = await renderDiagramSvg({ chart: CHART, id: "diagram-dark", dark: true });
    // Both must render the chart; what tells the palettes apart is the colour.
    expect(light).toContain("请求进入");
    expect(dark).toContain("请求进入");
    // Node fill: the light token #e8f0fe against the dark one #1c2b3a.
    // mermaid 13 writes paint as SVG attributes; CSS variables must stay off
    // so the sanitized SVG remains self-contained after injection.
    expect(light).toContain('fill="#e8f0fe"');
    expect(dark).toContain('fill="#1c2b3a"');
    expect(dark).not.toContain('fill="#e8f0fe"');
    expect(light).not.toContain("var(--_");
  }, 30_000);

  it("serializes overlapping renders so a theme switch cannot repaint a chart", async () => {
    // Both run without awaiting in between: the second initialize would
    // otherwise land while the first render is still in flight and decide its
    // palette.
    const [light, dark] = await Promise.all([
      renderDiagramSvg({ chart: CHART, id: "parallel-light", dark: false }),
      renderDiagramSvg({ chart: CHART, id: "parallel-dark", dark: true }),
    ]);
    expect(light).toContain('fill="#e8f0fe"');
    expect(dark).toContain('fill="#1c2b3a"');
  }, 30_000);

  it("skips a queued render once a newer chart arrives for the same id", async () => {
    // Queue two charts for one id without awaiting: the stale run must reject
    // without rendering, instead of finishing an obsolete pass that its caller
    // already stopped waiting for and delaying the chart on screen.
    const stale = renderDiagramSvg({
      chart: 'flowchart LR\n  X["stale"] --> Y["stale"]',
      id: "diagram-superseded",
      dark: false,
    });
    const fresh = renderDiagramSvg({ chart: CHART, id: "diagram-superseded", dark: false });
    await expect(stale).rejects.toThrow(/superseded/i);
    expect(await fresh).toContain("请求进入");
  }, 30_000);

  it("keeps labels as SVG text even when the chart directs htmlLabels on", async () => {
    // An %%{init}%% directive overrides the config-level htmlLabels: false
    // unless htmlLabels is a secure key, putting every label back into a
    // <foreignObject>, which the sanitize pass strips.
    const svg = await renderDiagramSvg({
      chart: `%%{init: {"htmlLabels": true}}%%\n${CHART}`,
      id: "diagram-directive",
      dark: false,
    });
    expect(svg).not.toContain("<foreignObject");
    expect(svg).toContain("<text");
    expect(svg).toContain("请求进入");
  }, 30_000);

  it("rejects on a chart mermaid cannot parse, even after repair", async () => {
    await expect(
      renderDiagramSvg({
        chart: "flowchart TB\n  this is not a chart",
        id: "diagram-bad",
        dark: false,
      }),
    ).rejects.toThrow();
  }, 30_000);
});
