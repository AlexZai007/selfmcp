import React from "react";
import { linearTiming, TransitionSeries } from "@remotion/transitions";
import { fade } from "@remotion/transitions/fade";
import { Img, interpolate, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import {
  BLUE, Caret, Check, Chip, FONT, GREEN, INK, LINE, MONO, MUTED, SHADOW, Window, sp, typed,
} from "../ui";
import { Step } from "./Step";

const CMD = "claude mcp add --transport http exa https://mcp.exa.ai/mcp";

const Card: React.FC<{ children: React.ReactNode; style?: React.CSSProperties }> = ({
  children,
  style,
}) => (
  <div
    style={{
      background: "#fff",
      borderRadius: 22,
      border: `1px solid ${LINE}`,
      boxShadow: SHADOW,
      fontFamily: FONT,
      ...style,
    }}
  >
    {children}
  </div>
);

const Fingerprint: React.FC<{ size?: number; color?: string }> = ({ size = 40, color = "#fff" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="1.8" strokeLinecap="round">
    <path d="M12 11v3a8 8 0 0 1-1.2 4.2" />
    <path d="M8.5 9.5A3.5 3.5 0 0 1 15.5 11v2.5a11 11 0 0 1-.8 4" />
    <path d="M5.6 7.5A7.5 7.5 0 0 1 19.5 11v1.5" />
    <path d="M5 11v2a12 12 0 0 0 1 4.5" />
    <path d="M9 13.5a14 14 0 0 1-1 5" />
  </svg>
);

/* 1. Paste */
const S1: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const card = sp(frame, fps, 4);
  const t = typed(CMD, frame, 16, 1.6);
  const market = sp(frame, fps, 70);
  return (
    <Step n={1} text={<>Paste the command you'd put in Claude's config.</>}>
      <div style={{ display: "flex", flexDirection: "column", gap: 28, width: 640, opacity: card, translate: `0px ${(1 - card) * 40}px` }}>
        <Card style={{ padding: 30 }}>
          <div style={{ fontSize: 30, fontWeight: 700, color: INK }}>Add an MCP</div>
          <div
            style={{
              marginTop: 18,
              minHeight: 120,
              border: `2px solid ${BLUE}`,
              borderRadius: 14,
              padding: "16px 18px",
              fontFamily: MONO,
              fontSize: 25,
              lineHeight: 1.4,
              color: INK,
              overflowWrap: "anywhere",
            }}
          >
            {t}
            {t.length < CMD.length ? <Caret frame={frame} color={BLUE} /> : null}
          </div>
        </Card>
        <div style={{ opacity: market, translate: `0px ${(1 - market) * 20}px` }}>
          <div style={{ fontFamily: FONT, fontSize: 30, fontWeight: 600, color: MUTED, marginBottom: 16 }}>
            …or pick one from the marketplace
          </div>
          <div style={{ display: "flex", gap: 14 }}>
            {["GitHub", "Figma", "Web search"].map((m) => (
              <Chip key={m} tone="grey" mono={false} size={28} style={{ background: "#fff" }}>
                {m}
              </Chip>
            ))}
          </div>
        </div>
      </div>
    </Step>
  );
};

/* 2. Review + Touch ID — real panel screenshot */
const SX = 834, SY = 80, SW = 842, SH = 362, W = 640;
const S2: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const card = sp(frame, fps, 4);
  const btn = sp(frame, fps, 40);
  const press = interpolate(frame, [62, 70, 80], [1, 0.94, 1], { extrapolateLeft: "clamp", extrapolateRight: "clamp" });
  const ok = sp(frame, fps, 76, 14);
  const k = W / SW;
  return (
    <Step n={2} text={<>See what it can reach. Approve with Touch ID.</>}>
      <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 30 }}>
        <div
          style={{
            width: W,
            height: SH * k,
            borderRadius: 22,
            overflow: "hidden",
            position: "relative",
            boxShadow: SHADOW,
            border: `1px solid ${LINE}`,
            background: "#fff",
            opacity: card,
            translate: `0px ${(1 - card) * 40}px`,
          }}
        >
          <Img
            src={staticFile("review-light.webp")}
            style={{ position: "absolute", width: 2160 * k, left: -SX * k, top: -SY * k }}
          />
        </div>
        <div
          style={{
            width: W,
            height: 84,
            borderRadius: 18,
            background: ok > 0.5 ? GREEN : INK,
            color: "#fff",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 16,
            fontFamily: FONT,
            fontSize: 32,
            fontWeight: 700,
            opacity: btn,
            scale: press,
            translate: `0px ${(1 - btn) * 30}px`,
          }}
        >
          {ok > 0.5 ? (
            <>
              <Check size={36} color="#fff" tick={GREEN} /> <span>Approved</span>
            </>
          ) : (
            <>
              <Fingerprint size={38} /> Install
            </>
          )}
        </div>
      </div>
    </Step>
  );
};

/* 3. Runs on your server */
const S3: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const box = sp(frame, fps, 4);
  const rows = [
    { n: "github", d: 0 },
    { n: "figma", d: 0 },
    { n: "exa", d: 30 },
  ];
  return (
    <Step n={3} text={<>It runs on your server.</>}>
      <Card style={{ width: 600, padding: 32, opacity: box, translate: `0px ${(1 - box) * 40}px` }}>
        <div style={{ display: "flex", alignItems: "center", gap: 14, fontSize: 30, fontWeight: 700, color: INK }}>
          <svg width={34} height={34} viewBox="0 0 24 24" fill="none" stroke={INK} strokeWidth="2">
            <rect x="3" y="4" width="18" height="7" rx="2" />
            <rect x="3" y="13" width="18" height="7" rx="2" />
            <circle cx="7" cy="7.5" r="1" fill={INK} />
            <circle cx="7" cy="16.5" r="1" fill={INK} />
          </svg>
          your server
        </div>
        <div style={{ marginTop: 22, display: "flex", flexDirection: "column", gap: 14 }}>
          {rows.map((r) => {
            const p = r.d ? sp(frame, fps, r.d, 14) : 1;
            const isNew = r.d > 0;
            return (
              <div
                key={r.n}
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  padding: "16px 22px",
                  borderRadius: 14,
                  background: isNew ? "#eef3fe" : "#f5f5f7",
                  border: `1px solid ${isNew ? "rgba(37,99,235,0.35)" : LINE}`,
                  opacity: p,
                  scale: 0.9 + 0.1 * p,
                }}
              >
                <span style={{ fontFamily: MONO, fontSize: 30, fontWeight: 700, color: isNew ? BLUE : INK }}>{r.n}</span>
                <span style={{ display: "flex", alignItems: "center", gap: 10, fontSize: 26, fontWeight: 600, color: GREEN }}>
                  <span style={{ width: 12, height: 12, borderRadius: 6, background: GREEN }} />
                  running
                </span>
              </div>
            );
          })}
        </div>
      </Card>
    </Step>
  );
};

/* 4. Every AI can use it */
const apps = [
  { t: "Claude Code", dark: true },
  { t: "claude.ai · phone", dark: false },
  { t: "Codex", dark: false },
];
const S4: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const tag = sp(frame, fps, 100);
  return (
    <Step n={4} text={<>Every AI can use it now. <span style={{ color: BLUE }}>No reconnect.</span></>}>
      <div style={{ display: "flex", flexDirection: "column", gap: 22 }}>
        {apps.map((a, i) => {
          const app = sp(frame, fps, 4 + i * 5);
          const chip = sp(frame, fps, 30 + i * 16, 14);
          return (
            <div key={a.t} style={{ opacity: app, translate: `${(1 - app) * 40}px 0px` }}>
              <Window title={a.t} width={600} height={140} dark={a.dark} highlight={chip}>
                <div style={{ display: "flex", alignItems: "center", gap: 14, opacity: chip, translate: `0px ${(1 - chip) * 14}px` }}>
                  <Chip size={28}>exa.web_search</Chip>
                  <Check size={30} />
                </div>
              </Window>
            </div>
          );
        })}
        <div style={{ textAlign: "center", fontFamily: FONT, fontSize: 30, fontWeight: 600, color: MUTED, opacity: tag }}>
          Add once. Every AI has it.
        </div>
      </div>
    </Step>
  );
};

const T = 10;
export const ADD_MCP_FRAMES = 135 + 135 + 105 + 170 - 3 * T;

export const AddMcp: React.FC = () => {
  const tr = <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: T })} />;
  return (
    <TransitionSeries style={{ background: "#fff" }}>
      <TransitionSeries.Sequence durationInFrames={135} name="Paste"><S1 /></TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={135} name="Approve"><S2 /></TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={105} name="Runs"><S3 /></TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={170} name="EveryAI"><S4 /></TransitionSeries.Sequence>
    </TransitionSeries>
  );
};
