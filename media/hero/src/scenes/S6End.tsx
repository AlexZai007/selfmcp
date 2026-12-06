import React from "react";
import { Img, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { BLUE, Bg, FONT, MONO, MUTED, sp } from "../ui";

export const S6End: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const logo = sp(frame, fps, 0, 14);
  const l1 = sp(frame, fps, 12);
  const l2 = sp(frame, fps, 20);
  return (
    <Bg>
      <div
        style={{
          position: "absolute",
          inset: 0,
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
        }}
      >
        <Img
          src={staticFile("logo-light.svg")}
          style={{ width: 520, height: 151, opacity: logo, scale: 0.9 + 0.1 * logo }}
        />
        <div
          style={{
            marginTop: 30,
            fontFamily: FONT,
            fontSize: 36,
            fontWeight: 500,
            color: MUTED,
            opacity: l1,
          }}
        >
          Open source · your server · AGPL-3.0
        </div>
        <div
          style={{
            marginTop: 22,
            fontFamily: MONO,
            fontSize: 34,
            fontWeight: 600,
            color: BLUE,
            opacity: l2,
          }}
        >
          github.com/AlexZai007/selfmcp
        </div>
      </div>
    </Bg>
  );
};
