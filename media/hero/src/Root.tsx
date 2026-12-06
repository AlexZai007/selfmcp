import React from "react";
import { Composition, Folder } from "remotion";
import { Hero, HERO_FRAMES } from "./Hero";
import { AddMcp, ADD_MCP_FRAMES } from "./addmcp/AddMcp";
import { S1Problem } from "./scenes/S1Problem";
import { S2Link } from "./scenes/S2Link";
import { S3Connect } from "./scenes/S3Connect";
import { S4Magic } from "./scenes/S4Magic";
import { S5Install } from "./scenes/S5Install";
import { S6End } from "./scenes/S6End";

const base = { fps: 30, width: 1280, height: 720 };

export const RemotionRoot: React.FC = () => (
  <>
    <Composition id="Hero" component={Hero} durationInFrames={HERO_FRAMES} {...base} />
    <Composition id="AddMcp" component={AddMcp} durationInFrames={ADD_MCP_FRAMES} {...base} />
    <Composition id="Poster" component={() => <S2Link still />} durationInFrames={1} {...base} />
    <Folder name="Scenes">
      <Composition id="S1" component={S1Problem} durationInFrames={120} {...base} />
      <Composition id="S2" component={S2Link} durationInFrames={135} {...base} />
      <Composition id="S3" component={S3Connect} durationInFrames={210} {...base} />
      <Composition id="S4" component={S4Magic} durationInFrames={300} {...base} />
      <Composition id="S5" component={S5Install} durationInFrames={180} {...base} />
      <Composition id="S6" component={S6End} durationInFrames={105} {...base} />
    </Folder>
  </>
);
