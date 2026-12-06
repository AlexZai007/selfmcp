import React from "react";
import { useCurrentFrame, useVideoConfig } from "remotion";
import { BLUE, Bg, FONT, INK, LINE, sp } from "../ui";

export const Step: React.FC<{
  n: number;
  text: React.ReactNode;
  children: React.ReactNode;
}> = ({ n, text, children }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const a = sp(frame, fps, 0);
  const b = sp(frame, fps, 6);
  return (
    <Bg>
      <div
        style={{
          position: "absolute",
          left: 70,
          top: 0,
          bottom: 0,
          width: 450,
          display: "flex",
          flexDirection: "column",
          justifyContent: "center",
          gap: 28,
        }}
      >
        <div
          style={{
            width: 72,
            height: 72,
            borderRadius: 36,
            background: BLUE,
            color: "#fff",
            fontFamily: FONT,
            fontSize: 40,
            fontWeight: 800,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            scale: 0.6 + 0.4 * a,
            opacity: a,
          }}
        >
          {n}
        </div>
        <div
          style={{
            fontFamily: FONT,
            fontSize: 44,
            lineHeight: 1.18,
            fontWeight: 800,
            letterSpacing: -1.2,
            color: INK,
            opacity: b,
            translate: `0px ${(1 - b) * 20}px`,
          }}
        >
          {text}
        </div>
        <div style={{ display: "flex", gap: 10, marginTop: 8 }}>
          {[1, 2, 3, 4].map((i) => (
            <div
              key={i}
              style={{
                width: i === n ? 34 : 12,
                height: 12,
                borderRadius: 6,
                background: i <= n ? BLUE : LINE,
              }}
            />
          ))}
        </div>
      </div>
      <div
        style={{
          position: "absolute",
          left: 560,
          right: 60,
          top: 0,
          bottom: 0,
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        {children}
      </div>
    </Bg>
  );
};
