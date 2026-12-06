import React from "react";
import { Img, staticFile, useCurrentFrame, useVideoConfig } from "remotion";
import { BLUE, Bg, Caret, FONT, INK, MONO, SHADOW, sp, typed } from "../ui";

export const URL = "https://you.selfmcp.dev/mcp";

export const S2Link: React.FC<{ still?: boolean }> = ({ still }) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();
  const f = still ? 200 : frame;
  const pill = sp(f, fps, 2);
  const t = typed(URL, f, 10, 1.1);
  const s1 = sp(f, fps, 48);
  const s2 = sp(f, fps, 60);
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
          gap: 56,
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 18,
            padding: "22px 36px 22px 26px",
            borderRadius: 999,
            background: "#fff",
            boxShadow: `${SHADOW}, 0 0 0 2px rgba(37,99,235,${0.15 + 0.5 * s1})`,
            opacity: pill,
            scale: 0.85 + 0.15 * pill,
          }}
        >
          <Img src={staticFile("mark.svg")} style={{ width: 48, height: 48 }} />
          <div
            style={{
              fontFamily: MONO,
              fontSize: 44,
              fontWeight: 600,
              color: INK,
              minWidth: 760,
            }}
          >
            {t.startsWith("https://you") ? (
              <>
                https://<span style={{ color: BLUE }}>you</span>
                {t.slice(11)}
              </>
            ) : (
              t
            )}
            {t.length < URL.length ? <Caret frame={f} color={BLUE} /> : null}
          </div>
        </div>
        <div
          style={{
            fontFamily: FONT,
            fontWeight: 800,
            fontSize: 84,
            letterSpacing: -2.5,
            color: INK,
            display: "flex",
            gap: 26,
          }}
        >
          <span style={{ opacity: s1, translate: `0px ${(1 - s1) * 30}px` }}>
            One link.
          </span>
          <span style={{ opacity: s2, translate: `0px ${(1 - s2) * 30}px` }}>
            Any AI knows <span style={{ color: BLUE }}>you.</span>
          </span>
        </div>
      </div>
    </Bg>
  );
};
