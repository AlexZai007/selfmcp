import React from "react";
import { spring } from "remotion";

export const INK = "#1c1c1e";
export const MUTED = "#6e6e73";
export const LINE = "#e5e5ea";
export const BLUE = "#2563eb";
export const BLUE_SOFT = "#eef3fe";
export const GREEN = "#16a34a";
export const FONT =
  '-apple-system, "SF Pro Display", "SF Pro Text", Inter, "Helvetica Neue", Helvetica, Arial, sans-serif';
export const MONO = '"SF Mono", ui-monospace, Menlo, Monaco, monospace';
export const SHADOW =
  "0 1px 2px rgba(0,0,0,0.06), 0 12px 40px rgba(0,0,0,0.10)";

export const sp = (
  frame: number,
  fps: number,
  delay = 0,
  damping = 200,
  durationInFrames?: number,
) =>
  spring({
    frame: frame - delay,
    fps,
    config: { damping },
    durationInFrames,
  });

export const typed = (text: string, frame: number, start: number, cps = 1.4) =>
  text.slice(0, Math.max(0, Math.floor((frame - start) * cps)));

export const Caret: React.FC<{ frame: number; color?: string }> = ({
  frame,
  color = INK,
}) => (
  <span
    style={{
      display: "inline-block",
      width: 3,
      height: "1em",
      marginLeft: 3,
      verticalAlign: "-0.12em",
      background: color,
      opacity: Math.floor(frame / 15) % 2 === 0 ? 1 : 0,
    }}
  />
);

export const Headline: React.FC<{
  children: React.ReactNode;
  frame: number;
  fps: number;
  delay?: number;
  size?: number;
  top?: number;
}> = ({ children, frame, fps, delay = 0, size = 56, top = 64 }) => {
  const p = sp(frame, fps, delay);
  return (
    <div
      style={{
        position: "absolute",
        top,
        left: 0,
        right: 0,
        textAlign: "center",
        fontFamily: FONT,
        fontWeight: 700,
        fontSize: size,
        letterSpacing: -1.2,
        color: INK,
        opacity: p,
        translate: `0px ${(1 - p) * 24}px`,
      }}
    >
      {children}
    </div>
  );
};

export const Window: React.FC<{
  title: string;
  width: number;
  height: number;
  dark?: boolean;
  highlight?: number; // 0..1 blue glow
  style?: React.CSSProperties;
  children?: React.ReactNode;
}> = ({ title, width, height, dark, highlight = 0, style, children }) => (
  <div
    style={{
      width,
      height,
      borderRadius: 18,
      background: dark ? "#1c1c1e" : "#fff",
      boxShadow: `${SHADOW}, 0 0 0 ${2 + highlight * 2}px rgba(37,99,235,${highlight}), 0 0 ${48 * highlight}px rgba(37,99,235,${0.35 * highlight})`,
      border: `1px solid ${dark ? "#2c2c2e" : LINE}`,
      overflow: "hidden",
      display: "flex",
      flexDirection: "column",
      fontFamily: FONT,
      ...style,
    }}
  >
    <div
      style={{
        height: 44,
        display: "flex",
        alignItems: "center",
        padding: "0 16px",
        gap: 8,
        borderBottom: `1px solid ${dark ? "#2c2c2e" : LINE}`,
        flexShrink: 0,
      }}
    >
      {[0, 1, 2].map((i) => (
        <div
          key={i}
          style={{
            width: 12,
            height: 12,
            borderRadius: 6,
            background: dark ? "#48484a" : "#d1d1d6",
          }}
        />
      ))}
      <div
        style={{
          flex: 1,
          textAlign: "center",
          marginRight: 52,
          fontSize: 20,
          fontWeight: 600,
          color: dark ? "#d1d1d6" : MUTED,
        }}
      >
        {title}
      </div>
    </div>
    <div style={{ flex: 1, position: "relative", padding: 22 }}>{children}</div>
  </div>
);

export const Chip: React.FC<{
  children: React.ReactNode;
  style?: React.CSSProperties;
  mono?: boolean;
  tone?: "blue" | "grey" | "green";
  size?: number;
}> = ({ children, style, mono = true, tone = "blue", size = 26 }) => {
  const c =
    tone === "blue"
      ? { bg: BLUE_SOFT, fg: BLUE, bd: "rgba(37,99,235,0.25)" }
      : tone === "green"
        ? { bg: "#ecfdf3", fg: GREEN, bd: "rgba(22,163,74,0.25)" }
        : { bg: "#f2f2f7", fg: MUTED, bd: LINE };
  return (
    <div
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 10,
        padding: "10px 18px",
        borderRadius: 999,
        background: c.bg,
        color: c.fg,
        border: `1px solid ${c.bd}`,
        fontFamily: mono ? MONO : FONT,
        fontSize: size,
        fontWeight: 600,
        whiteSpace: "nowrap",
        ...style,
      }}
    >
      {children}
    </div>
  );
};

export const Check: React.FC<{ size?: number; color?: string; tick?: string }> = ({
  size = 28,
  color = GREEN,
  tick = "#fff",
}) => (
  <svg width={size} height={size} viewBox="0 0 24 24">
    <circle cx="12" cy="12" r="12" fill={color} />
    <path
      d="M7 12.5l3.2 3.2L17 9"
      stroke={tick}
      strokeWidth="2.6"
      fill="none"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const Bg: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div
    style={{
      position: "absolute",
      inset: 0,
      background: "radial-gradient(ellipse at 50% 40%, #ffffff 0%, #f7f7f9 100%)",
      fontFamily: FONT,
      color: INK,
      overflow: "hidden",
    }}
  >
    {children}
  </div>
);
