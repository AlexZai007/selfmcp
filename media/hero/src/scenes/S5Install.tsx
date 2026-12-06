import React from "react";
import { interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import { BLUE, Bg, Check, FONT, Headline, INK, LINE, MUTED, SHADOW, sp } from "../ui";

const steps = ["Server ready", "self installed", "HTTPS link", "AIs connected"];

const Spinner: React.FC<{ frame: number }> = ({ frame }) => (
  <svg width={28} height={28} viewBox="0 0 24 24" style={{ rotate: `${frame * 14}deg` }}>
    <circle cx="12" cy="12" r="9" stroke={LINE} strokeWidth="3" fill="none" />
    <path d="M12 3a9 9 0 0 1 9 9" stroke={BLUE} strokeWidth="3" fill="none" strokeLinecap="round" />
  </svg>
);

export const S5Install: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const bubble = sp(frame, fps, 12, 14);
  const done = sp(frame, fps, 128);
  return (
    <Bg>
      <Headline frame={frame} fps={fps} size={60} top={58}>
        Install: <span style={{ color: BLUE }}>paste one message.</span>
      </Headline>

      <div
        style={{
          position: "absolute",
          top: 180,
          left: 200,
          width: 880,
          background: BLUE,
          color: "#fff",
          fontFamily: FONT,
          fontSize: 34,
          lineHeight: 1.35,
          fontWeight: 500,
          padding: "24px 32px",
          borderRadius: "30px 30px 8px 30px",
          boxShadow: "0 18px 50px rgba(37,99,235,0.25)",
          opacity: bubble,
          scale: 0.92 + 0.08 * bubble,
          translate: `0px ${(1 - bubble) * 40}px`,
          transformOrigin: "right bottom",
        }}
      >
        Install SelfMCP for me: https://github.com/AlexZai007/selfmcp — my server is
        203.0.113.10, user root
      </div>

      <div
        style={{
          position: "absolute",
          top: 410,
          left: 0,
          right: 0,
          display: "flex",
          justifyContent: "center",
          gap: 22,
        }}
      >
        {steps.map((s, i) => {
          const start = 40 + i * 20;
          const ok = frame >= start + 16;
          const appear = sp(frame, fps, start);
          return (
            <div
              key={s}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 12,
                padding: "16px 22px",
                borderRadius: 18,
                background: "#fff",
                border: `1px solid ${LINE}`,
                boxShadow: SHADOW,
                fontFamily: FONT,
                fontSize: 28,
                fontWeight: 600,
                color: ok ? INK : MUTED,
                opacity: appear,
                translate: `0px ${(1 - appear) * 20}px`,
              }}
            >
              {ok ? (
                <div style={{ display: "flex", scale: interpolate(frame, [start + 16, start + 22], [0.5, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" }) }}>
                  <Check size={28} />
                </div>
              ) : (
                <Spinner frame={frame} />
              )}
              {s}
            </div>
          );
        })}
      </div>

      <div
        style={{
          position: "absolute",
          top: 548,
          left: 0,
          right: 0,
          textAlign: "center",
          fontFamily: FONT,
          fontSize: 60,
          fontWeight: 800,
          letterSpacing: -1.8,
          color: INK,
          opacity: done,
          scale: 0.94 + 0.06 * done,
        }}
      >
        Done. Every AI now has <span style={{ color: BLUE }}>self</span>.
      </div>
    </Bg>
  );
};
