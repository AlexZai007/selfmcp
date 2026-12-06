import React from "react";
import { Img, interpolate, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { BLUE, Bg, Check, FONT, Headline, INK, LINE, MONO, SHADOW, sp } from "../ui";

const apps = ["Claude Code", "claude.ai", "Codex"];
const sats = ["Memory", "Skills", "MCPs", "Vault", "Telegram & mail"];
const HUB = { x: 890, y: 400 };
const CARD = { x: 80, w: 300, h: 96 };
const cardY = (i: number) => 200 + i * 150; // top
const R = 225;

export const S3Connect: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const hub = sp(frame, fps, 4, 14);
  return (
    <Bg>
      <Headline frame={frame} fps={fps} delay={0} size={60} top={52}>
        Connect once. <span style={{ color: BLUE }}>Everything follows.</span>
      </Headline>

      {/* connection lines */}
      <svg width={1280} height={720} style={{ position: "absolute", inset: 0 }}>
        {apps.map((_, i) => {
          const start = 40 + i * 22 + 20;
          const p = interpolate(frame, [start, start + 16], [0, 1], {
            extrapolateLeft: "clamp",
            extrapolateRight: "clamp",
          });
          const x1 = CARD.x + CARD.w;
          const y1 = cardY(i) + CARD.h / 2;
          const x2 = HUB.x - 80;
          const y2 = HUB.y;
          const len = Math.hypot(x2 - x1, y2 - y1);
          return (
            <line
              key={i}
              x1={x1}
              y1={y1}
              x2={x2}
              y2={y2}
              stroke={BLUE}
              strokeWidth={3}
              strokeLinecap="round"
              strokeDasharray={len}
              strokeDashoffset={len * (1 - p)}
              opacity={0.55}
            />
          );
        })}
        <circle
          cx={HUB.x}
          cy={HUB.y}
          r={R}
          fill="none"
          stroke={LINE}
          strokeWidth={2}
          strokeDasharray="6 10"
          opacity={hub}
        />
      </svg>

      {/* app cards */}
      {apps.map((a, i) => {
        const appear = sp(frame, fps, 6 + i * 5);
        const arrive = 40 + i * 22 + 18;
        const lit = sp(frame, fps, arrive, 12);
        return (
          <div
            key={a}
            style={{
              position: "absolute",
              left: CARD.x,
              top: cardY(i),
              width: CARD.w,
              height: CARD.h,
              borderRadius: 20,
              background: "#fff",
              border: `1px solid ${LINE}`,
              boxShadow: `${SHADOW}, 0 0 0 ${3 * lit}px rgba(37,99,235,${lit}), 0 0 ${40 * lit}px rgba(37,99,235,${0.3 * lit})`,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              padding: "0 26px",
              fontFamily: FONT,
              fontSize: 32,
              fontWeight: 700,
              color: INK,
              opacity: appear,
              translate: `${(1 - appear) * -40}px 0px`,
            }}
          >
            {a}
            <div style={{ display: "flex", opacity: lit, scale: 0.4 + 0.6 * lit }}>
              <Check size={34} color={BLUE} />
            </div>
          </div>
        );
      })}

      {/* flying link pills */}
      {apps.map((_, i) => {
        const start = 40 + i * 22;
        const p = interpolate(frame, [start, start + 18], [0, 1], {
          extrapolateLeft: "clamp",
          extrapolateRight: "clamp",
        });
        const eased = 1 - Math.pow(1 - p, 3);
        const tx = CARD.x + CARD.w / 2;
        const ty = cardY(i) + CARD.h / 2;
        const x = HUB.x + (tx - HUB.x) * eased;
        const y = HUB.y + (ty - HUB.y) * eased - Math.sin(eased * Math.PI) * 60;
        const vis = p > 0 && p < 1 ? 1 : 0;
        return (
          <div
            key={i}
            style={{
              position: "absolute",
              left: x - 70,
              top: y - 22,
              width: 140,
              height: 44,
              borderRadius: 22,
              background: BLUE,
              color: "#fff",
              fontFamily: MONO,
              fontSize: 22,
              fontWeight: 700,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              opacity: vis,
              boxShadow: "0 8px 24px rgba(37,99,235,0.4)",
            }}
          >
            /mcp
          </div>
        );
      })}

      {/* satellites */}
      {sats.map((s, i) => {
        const a = sp(frame, fps, 24 + i * 6, 14);
        const ang = (-90 + i * 72 + frame * 0.22) * (Math.PI / 180);
        const x = HUB.x + Math.cos(ang) * R * a;
        const y = HUB.y + Math.sin(ang) * R * a;
        return (
          <div
            key={s}
            style={{
              position: "absolute",
              left: x,
              top: y,
              translate: "-50% -50%",
              padding: "12px 22px",
              borderRadius: 999,
              background: "#fff",
              border: `1px solid ${LINE}`,
              boxShadow: SHADOW,
              fontFamily: FONT,
              fontSize: 28,
              fontWeight: 600,
              color: INK,
              whiteSpace: "nowrap",
              opacity: a,
            }}
          >
            {s}
          </div>
        );
      })}

      {/* hub */}
      <div
        style={{
          position: "absolute",
          left: HUB.x - 80,
          top: HUB.y - 80,
          width: 160,
          height: 160,
          borderRadius: 80,
          background: "#fff",
          boxShadow: `${SHADOW}, 0 0 0 3px ${BLUE}`,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          gap: 2,
          scale: hub,
        }}
      >
        <Img src={staticFile("mark.svg")} style={{ width: 64, height: 64 }} />
        <div style={{ fontFamily: MONO, fontSize: 32, fontWeight: 700, color: INK }}>
          self
        </div>
      </div>
    </Bg>
  );
};
