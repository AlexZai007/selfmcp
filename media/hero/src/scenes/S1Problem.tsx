import React from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";
import { Bg, Chip, Headline, INK, MONO, Window, sp } from "../ui";

const apps = [
  { title: "Claude Code", dark: true, line: "Who are you?", chip: "keys.env" },
  { title: "claude.ai", dark: false, line: "Which tools?", chip: "mcp.json" },
  { title: "Codex", dark: false, line: "Start over?", chip: "config.toml" },
];

export const S1Problem: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  return (
    <Bg>
      <Headline frame={frame} fps={fps} delay={4} size={64} top={110}>
        Every AI starts from zero.
      </Headline>
      <div
        style={{
          position: "absolute",
          top: 270,
          left: 0,
          right: 0,
          display: "flex",
          justifyContent: "center",
          gap: 44,
        }}
      >
        {apps.map((a, i) => {
          const p = sp(frame, fps, 14 + i * 6);
          const jig = Math.sin((frame + i * 20) / 6) * 2;
          return (
            <div
              key={a.title}
              style={{
                position: "relative",
                opacity: p,
                translate: `0px ${(1 - p) * 60}px`,
                scale: 0.9 + 0.1 * p,
              }}
            >
              <Window title={a.title} width={350} height={200} dark={a.dark}>
                <div
                  style={{
                    fontFamily: a.dark ? MONO : undefined,
                    fontSize: 34,
                    fontWeight: 600,
                    color: a.dark ? "#f2f2f7" : INK,
                    marginTop: 8,
                  }}
                >
                  {a.dark ? <span style={{ color: "#8e8e93" }}>&gt; </span> : null}
                  {a.line}
                </div>
              </Window>
              <Chip
                tone="grey"
                size={24}
                style={{
                  position: "absolute",
                  bottom: -26,
                  right: 18 + i * 30,
                  rotate: `${(i - 1) * 5 + jig}deg`,
                  opacity: sp(frame, fps, 40 + i * 6),
                  background: "#fff",
                }}
              >
                {a.chip}
              </Chip>
            </div>
          );
        })}
      </div>
    </Bg>
  );
};
