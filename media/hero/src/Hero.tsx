import React from "react";
import { linearTiming, TransitionSeries } from "@remotion/transitions";
import { fade } from "@remotion/transitions/fade";
import { S1Problem } from "./scenes/S1Problem";
import { S2Link } from "./scenes/S2Link";
import { S3Connect } from "./scenes/S3Connect";
import { S4Magic } from "./scenes/S4Magic";
import { S5Install } from "./scenes/S5Install";
import { S6End } from "./scenes/S6End";

const T = 10;
export const HERO_FRAMES = 120 + 135 + 210 + 300 + 180 + 105 - 5 * T;

export const Hero: React.FC = () => {
  const tr = <TransitionSeries.Transition presentation={fade()} timing={linearTiming({ durationInFrames: T })} />;
  return (
    <TransitionSeries style={{ background: "#fff" }}>
      <TransitionSeries.Sequence durationInFrames={120} name="Problem">
        <S1Problem />
      </TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={135} name="Link">
        <S2Link />
      </TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={210} name="Connect">
        <S3Connect />
      </TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={300} name="Magic">
        <S4Magic />
      </TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={180} name="Install">
        <S5Install />
      </TransitionSeries.Sequence>
      {tr}
      <TransitionSeries.Sequence durationInFrames={105} name="End">
        <S6End />
      </TransitionSeries.Sequence>
    </TransitionSeries>
  );
};
