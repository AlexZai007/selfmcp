import React from "react";
import { interpolate, useCurrentFrame, useVideoConfig } from "remotion";
import {
  BLUE, Bg, Caret, Check, Chip, FONT, GREEN, INK, LINE, MONO, MUTED, Window, sp, typed,
} from "../ui";

const MSG = "Reply to Anna that the invoice is paid and add it to my notes";
const CMD = "Deploy with my Hetzner key";

const Lock: React.FC<{ color?: string }> = ({ color = BLUE }) => (
  <svg width={24} height={24} viewBox="0 0 24 24">
    <rect x="4" y="10" width="16" height="11" rx="3" fill={color} />
    <path d="M8 10V7a4 4 0 0 1 8 0v3" stroke={color} strokeWidth="2.4" fill="none" />
  </svg>
);

const Row: React.FC<{ p: number; children: React.ReactNode }> = ({ p, children }) => (
  <div style={{ opacity: p, translate: `${(1 - p) * 40}px 0px` }}>{children}</div>
);

export const S4Magic: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const phone = sp(frame, fps, 0);
  const msg = typed(MSG, frame, 10, 1.5);
  const outA = interpolate(frame, [150, 165], [1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });
  const codex = sp(frame, fps, 165);
  const cmd = typed(CMD, frame, 178, 1.3);
  const dim = interpolate(frame, [155, 175], [1, 0.45], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });

  return (
    <Bg>
      {/* phone */}
      <div
        style={{
          position: "absolute",
          left: 90,
          top: 36,
          width: 340,
          height: 648,
          borderRadius: 54,
          background: "#1c1c1e",
          padding: 11,
          boxShadow: "0 30px 80px rgba(0,0,0,0.18)",
          opacity: phone * dim,
          translate: `0px ${(1 - phone) * 80}px`,
        }}
      >
        <div
          style={{
            width: "100%",
            height: "100%",
            borderRadius: 44,
            background: "#fff",
            overflow: "hidden",
            fontFamily: FONT,
            position: "relative",
          }}
        >
          <div
            style={{
              height: 92,
              borderBottom: `1px solid ${LINE}`,
              display: "flex",
              alignItems: "flex-end",
              justifyContent: "center",
              paddingBottom: 14,
              fontSize: 22,
              fontWeight: 700,
              color: MUTED,
            }}
          >
            claude.ai
          </div>
          <div style={{ padding: 18, display: "flex", flexDirection: "column", gap: 16 }}>
            <div
              style={{
                alignSelf: "flex-end",
                maxWidth: 270,
                background: BLUE,
                color: "#fff",
                fontSize: 27,
                lineHeight: 1.3,
                fontWeight: 500,
                padding: "14px 18px",
                borderRadius: "22px 22px 6px 22px",
                opacity: frame >= 10 ? 1 : 0,
              }}
            >
              {msg}
              {msg.length < MSG.length ? <Caret frame={frame} color="#fff" /> : null}
            </div>
            <div
              style={{
                alignSelf: "flex-start",
                display: "flex",
                alignItems: "center",
                gap: 10,
                background: "#f2f2f7",
                color: INK,
                fontSize: 27,
                fontWeight: 600,
                padding: "14px 18px",
                borderRadius: "22px 22px 22px 6px",
                opacity: sp(frame, fps, 108),
                translate: `0px ${(1 - sp(frame, fps, 108)) * 20}px`,
              }}
            >
              <Check size={26} /> Done.
            </div>
          </div>
        </div>
      </div>

      {/* part A: tool calls */}
      <div
        style={{
          position: "absolute",
          left: 510,
          top: 150,
          display: "flex",
          flexDirection: "column",
          gap: 30,
          opacity: outA,
          translate: `0px ${(1 - outA) * -30}px`,
        }}
      >
        <Row p={sp(frame, fps, 58)}>
          <div style={{ fontSize: 52, fontWeight: 800, letterSpacing: -1.5, marginBottom: 14 }}>
            Ask from your phone.
          </div>
        </Row>
        <Row p={sp(frame, fps, 66)}>
          <Chip size={32}>
            telegram.send <span style={{ color: MUTED, fontWeight: 500 }}>→ Anna</span>
            <Check size={28} />
          </Chip>
        </Row>
        <Row p={sp(frame, fps, 78)}>
          <Chip size={32}>
            notes.append <Check size={28} />
          </Chip>
        </Row>
        <Row p={sp(frame, fps, 90)}>
          <Chip size={32} tone="grey" style={{ background: "#fff" }}>
            <Lock color={INK} />
            <span style={{ color: INK }}>vault</span>
            <span style={{ letterSpacing: 2 }}>••••</span>
            <span style={{ fontFamily: FONT, color: INK }}>used, never shown</span>
          </Chip>
        </Row>
      </div>

      {/* part B: Codex */}
      <div
        style={{
          position: "absolute",
          left: 510,
          top: 120,
          opacity: codex,
          translate: `${(1 - codex) * 60}px 0px`,
        }}
      >
        <Window title="Codex" width={680} height={330} dark>
          <div style={{ fontFamily: MONO, fontSize: 30, color: "#f2f2f7", fontWeight: 600 }}>
            <span style={{ color: "#8e8e93" }}>&gt; </span>
            {cmd}
            {frame >= 178 && cmd.length < CMD.length ? <Caret frame={frame} color="#f2f2f7" /> : null}
          </div>
          <div
            style={{
              marginTop: 30,
              display: "flex",
              alignItems: "center",
              gap: 12,
              fontFamily: MONO,
              fontSize: 26,
              color: "#c7c7cc",
              opacity: sp(frame, fps, 206),
            }}
          >
            <Lock color="#c7c7cc" /> HETZNER_KEY <span style={{ letterSpacing: 2 }}>••••</span>
            <span style={{ fontFamily: FONT }}>used, never shown</span>
          </div>
          <div
            style={{
              marginTop: 26,
              display: "flex",
              alignItems: "center",
              gap: 12,
              fontFamily: MONO,
              fontSize: 30,
              fontWeight: 700,
              color: "#4ade80",
              opacity: sp(frame, fps, 224),
              scale: 0.9 + 0.1 * sp(frame, fps, 224),
              transformOrigin: "left center",
            }}
          >
            <Check size={30} color={GREEN} /> Deployed.
          </div>
        </Window>
        <div
          style={{
            marginTop: 48,
            fontFamily: FONT,
            fontSize: 56,
            fontWeight: 800,
            letterSpacing: -1.6,
            color: INK,
            opacity: sp(frame, fps, 240),
            translate: `0px ${(1 - sp(frame, fps, 240)) * 24}px`,
          }}
        >
          Same you. <span style={{ color: BLUE }}>Every AI.</span>
        </div>
      </div>
    </Bg>
  );
};
