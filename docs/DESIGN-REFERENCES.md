# Design references

What was actually consulted for the bubble's voice animation (December 2026),
what was kept and what was set aside. Nothing was copied: no code, image or
brand from these sources is in Plume. The bubble is drawn from scratch with
Pillow and numpy.

## Starting point

Three components shown on 21st.dev, supplied as screenshots:

- **Peek Blob**: a luminous blue mass on a light ground, with a cyan/pink
  chromatic fringe on its edges.
- **Siri Wave**: coloured lobes of light on black, mirrored about a centre
  line, white where they overlap.
- **Voice Powered Orb**: a glowing ring that reacts to the microphone.

## Sources searched

| Source | Query | Kept |
| --- | --- | --- |
| 21st | voice orb, audio reactive, siri | Siri Orb (pastel conic blend, reduced-motion support), Voice Orb (one orb, several states driven by one level), Siri Wave (mirrored lobes) |
| Refero | voice dictation listening indicator (iOS) | Siri screen: a single glossy orb on white, all the light in one object |
| Subframe Motion | audio-reactive voice orb | *Sonic orb*: listening and speaking as two distinct motions of the same object |
| Palate | voice AI orb, listening animation | Little that applies to a desktop overlay; *aqua-voice* (a dictation product) confirms the restraint of one cool accent on a near-white ground |
| Bencho registry | voice, orb, audio, wave | Nothing usable: web/React blocks, and Plume's bubble is a native Python window |

## Direction

- Keep the light frosted glass: the bubble lives over documents, mostly white.
- All colour is *light*, never paint: an orb (state), a ribbon (signal), a
  halo (presence). One palette, cyan, blue, violet and pink, shared by all three.
- One motion per state: listening swells and wobbles with the voice,
  transcribing sweeps a light round the orb and a pulse across the ribbon,
  done blooms once and draws a check.
- Silence calms everything without switching it off; the Windows "Show
  animations" setting slows it further and removes the entrance.
