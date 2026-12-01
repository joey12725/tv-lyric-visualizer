# Original presets

Every `.milk` file in this folder was written for this project and is covered by the project's MIT licence. Third-party presets (the cream-of-the-crop pack and its textures) are not in git: `scripts/setup.sh` fetches them.

## Geometric presets

These are original works made for this project. They are not copied or adapted from the preset pack or from another product's look. Crisp lines and shapes on a dark field, with colour that sits on a luminance ramp so a later palette map can recolour them: far or old marks stay dim, nearer or newer marks are brighter, and a beat lifts the newest mark toward white. Flash is how much of the picture pulses. A preset with "flashy" in the name is the high end: bright on the beat, still not a full-frame strobe.

- `geo-wire-tunnel.milk` — a tunnel of twelve polygonal rings flying toward the viewer and receding to a small ring at the centre. Brightness falls off with depth: far rings stay visible but dim, nearer rings have a bright core and a dimmer rim, so a four-colour map has more than one stop to land on. The tunnel morphs hexagon, square, triangle, then circle about every 56 s, crossing between two whole polygons rather than a fractional one. The twist breathes about every 58 s and stays under about thirty degrees from front to back, so the rings do not fan. Colour drifts slowly inside indigo and cyan. Flash: medium.
- `geo-lissajous-trail.milk` — a wide Lissajous in rose and cream: a bright core, a dimmer rose flank on either side, a dimmer ghost of the figure, and a short fading trail. The figure stays in the upper part of the frame, leaving a dark band along the bottom. The frequency ratio moves through 3:2, 5:4, 3:4, 2:3 and 5:3 about every 52 s, with a slow phase roll about every 90 s. Flash: low.
- `geo-spirograph.milk` — two crisp spirograph curves, about three quarters of the frame tall, sat up and to the right so the lower left stays dark for one line of words. Thin glowing lines: a brighter hypotrochoid and a dimmer second figure. The newest point of the stroke flares on the beat. Six looped figures (five, eight, four outside, eleven, three, seven outside) crossfade about every 24 s, and the two curves turn opposite ways. Flash: low.
- `geo-spirograph-b.milk` — the same family drawn by a pen: a dim groove of the whole figure and a bright head that traces it, leaving a short brighter trail. Different ratios (seven, five outside, four, nine outside, six, ten), turning the other way. The lower left stays dark. Flash: low.
- `geo-kaleidoscope.milk` — a line mandala of spokes, rings, beads and one motif (triangle, diamond or hexagon) around an open dark centre. Nothing is drawn inside that hole. The spokes and the beads turn opposite ways, fast enough to read in a couple of seconds. Fold count steps through 5, 8, 6, 4, 7 and 9 about every 50 s. The outer ring blooms on the beat. Colour sits on a luminance ramp. Flash: low.
- `geo-kaleidoscope-b.milk` — the same open centre, drawn as thick glowing arc petals in two counter-rotating layers. Fold count steps through 6, 4, 8, 3 and 5, and the arcs lengthen and brighten when the music is busy. Flash: low.
- `geo-concentric-polygons.milk` — nested polygons in amber, a brighter ring traveling outward. Side counts move through hexagons, squares, triangles and a mixed set about every 60 s, and the spacing breathes about every 74 s. Flash: low.
- `geo-perspective-grid.milk` — a receding floor of thin ruled lines under a dark sky. The horizon is a thin line. Slow ridges and a few faint stars sit in the sky, and a polygonal sun rises, sets and changes sides. A soft brightness wave runs down the floor toward the viewer, quicker on a beat. Camera height, grid density and speed step through four arrangements about every 70 s. Flash: low.
- `geo-perspective-grid-b.milk` — the same floor, with the vanishing point set to one side, a wider sky, and pewter-amber lines. A polygon crosses the sky while the density and the camera height step about every 62 s. Flash: low.
- `geo-wire-solid.milk` — two tumbling wireframe solids, near edges bright silver and far edges dim steel. The solid crossfades from cube to octahedron to a pair of tetrahedra about every 64 s. Flash: low.
- `geo-sunburst.milk` — rays and rings around a large dark centre, copper to gold. A slow outer crown and a faster inner wheel: the wheel flares toward white on a beat and stays inside the mid radius, so the hole stays dark. Five arrangements (fine corona, thick wheel, beaded lantern, counter-spin, spiral) about every 54 s, plus a thin ring that travels outward. Flash: high.
- `geo-sunburst-b.milk` — the same dark-centre burst, drawn as polygonal rings with the outer rays gathered into fans. Fan count and the ring's side count change about every 58 s. An inner wheel flares on the beat. Flash: high.
- `geo-orbit-dots.milk` — elliptical rings of large dots with bright cores, a tight rim and a short trail, not a wide glow. Inner rings are dimmer, outer rings are brighter, and a few accent dots on the outer rings sit near white. Neighbours turn opposite ways. Visible ring count moves through 8, 5, 6 and 4 about every 60 s, tilt about every 52 s, and squash about every 44 s. Flash: low.
- `geo-moire-gratings.milk` — three coarse line gratings, crossings near white. The angle between gratings changes about every 48 s, and the spacing breathes about every 58 s. Flash: low.
- `geo-starfield.milk` — outward streaks, dim when far and bright when near, with a few near-white heads and a dark centre. Three held modes about every 70 s: a straight warp, a spiral, and a slow drift of long trails. Bass and the section's energy surge the speed. Flash: low.
- `geo-starfield-b.milk` — the same outward flight in warm metal, drawn as dashes rather than solid streaks, with large near stars. Modes about every 68 s: a fast dash, a wide helix, and a sparse field of long tails. Flash: low.
- `geo-waveform-ribbon.milk` — an oscilloscope ribbon across the middle, a near-white core, a warm flank and dimmer echoes above and below. A slow travelling wave keeps the ribbon moving when the audio is quiet. Echo count moves through one, two and three about every 50 s, and thickness breathes about every 46 s. Flash: low.
- `geo-hex-grid-pulse.milk` — a flat honeycomb whose cells light in waves. The wave changes from rings to a spiral to a sweep about every 66 s, and the cell size breathes about every 84 s. Flash: medium.
- `geo-polygon-field.milk` — outlined triangles, squares and hexagons in the top and bottom bands, small and dim when far, large and bright when near, drifting and turning as they approach. The middle of the frame stays empty for words. The mix of sides changes about every 64 s, and a kick gives each shape a small extra spin and a brighter edge. Flash: low.
- `geo-polygon-field-b.milk` — fewer, larger squares and hexagons with a second inner outline, travelling across the top and bottom bands in opposite directions and turning as they come forward. Same empty middle. A kick still spins them. Flash: low.
- `geo-spectrum-bars.milk` — thirty-two rounded bars rising from a line about 62% down the frame, sixteen bands mirrored from the centre, with a dimmer reflection under the line that fades toward the bottom. Each band is normalised against its own slow level, so the picture is not stuck as two hills: fast attack, about a quarter-second fall, and a peak cap that hangs then drops. Kicks, mids and hats poke their own bands from the bass, mid and treble as well as the spectrum, and a quiet room sits as a low wandering skyline. The top of the frame stays dark. Flash: low.
- `geo-arc-rings.milk` — five thick circular arcs, each a different brightness, turning at different speeds and in different directions around an open dark centre, fast enough to read within a second. Arc length and the gaps change about every 54 s. Bass lengthens the arcs, and the leading end brightens on an onset. Flash: low.
- `geo-flashy-kaleidoscope.milk` — filled shards, petals, diamonds and arcs reflected into a kaleidoscope around a dark centre about 22% of the frame tall, left open for one word. Fold count steps through 8, 6, 10, 12, 7 and 9 about every 24 s, and the motif changes with it. The wheel turns slowly when the music is quiet and faster when it is busy. A beat lights a few extra shapes. The field behind them stays dark, and it never washes the whole frame white. Flash: high.
- `geo-flashy-kaleidoscope-b.milk` — the same open centre, opening on petals rather than shards, in teal and gold. Folds step through 7, 10, 6, 12, 8 and 9 about every 28 s, turning the other way, with the same quiet-when-the-music-is-quiet rule and a beat that drops bright petals into the wedges. Flash: high.
- `geo-light-tunnel-flashy.milk` — a fast tunnel of crisp square rings that flare toward white on every beat. About every 48 s it visits a hexagon and then a triangle for a few seconds, then returns to squares. The twist breathes about every 64 s and stays shallow, so the rings do not fan into hair. Flash: high.

## Original organic and Christmas pictures

Soft, flowing pictures made for the organic presets and the Christmas preset. Same rules: original
work, procedural, colour on several brightness tiers so a palette map still has stops to land on.
Music state lives in per-frame variables and is copied
to q every frame, and anything that follows the music is integrated per frame (`q27` drift, `q28`
wind, `q29` snowfall), never multiplied by `time`.

- `org-bokeh-drift.milk` — thirty-four soft out-of-focus discs of light at several depths drift
  slowly up and across a dark ground: near ones large and dim with a brighter rim, far ones small
  and bright. They twinkle on their own clocks and the far ones swell a little on the beat; drift
  speed follows the song's energy. Amber, rose, teal and pale gold, shifting very slowly. Flash: low.
- `xmas-snowy-night.milk` — a snowy night: a large evergreen on the right with drooping, snowy
  boughs, a spiral of about fifty warm fairy lights, baubles and a star; a small fir further off;
  snow drifts on the ground; snow in three depths. The lights twinkle and swell on the beat, the
  snow speeds up and leans into gusts with the music. The dark sky left of the tree is kept clear
  for words. Flash: low.
- `xmas-string-lights.milk` — two drooping strings of out-of-focus Christmas lights (red, green,
  gold, warm white, a little blue) across a dark plum night, with large faint discs behind and fine
  snow in front. Each bulb twinkles on its own clock; the strings swell on the beat and sway in
  gusts. The band between the strings is clear for words. Flash: low.

## Original realistic night scenes

Realistic night scenes in the spirit of the pack's aerial city (`martin - city lights`) and its
rainy window, which were favourites in testing. Same rules: original procedural work (none reuses martin's code or technique),
music state integrated per frame, flash low, a calm band kept for words.

- `org-night-flyover.milk` — a slow sideways helicopter glide over a city at night, seen from
  high up and tilted down. Each pixel walks a grid of city cells (an analytic ray against a box
  per cell, at most 48 cells) to find a tower or the ground. Towers of varied height, taller in
  slow-moving downtown districts; lit windows, warm in flats and cool in offices, with a few TV-blue
  ones; red warning lights blinking on the tall roofs on their own clocks; a few rooftop signs and
  some dark parks. Streets glow sodium orange (a few side streets are cool LED) with lamp pools and
  two lanes of traffic: white headlights one way, red tail-lights the other; wider avenues every
  third block. A dark river crosses the lower frame with broken reflections of the far bank, and
  bridges where the avenues cross it. Haze thickens toward the horizon. The comp adds a soft bloom.
  Reactivity: the bass level speeds the traffic and the glide and lifts the street glow; an onset
  starts a ring that travels out through the city and lights more windows as it passes; the
  energy integral drifts the glide speed. Every rate is integrated per frame. Idle: the glide,
  traffic and blinking carry on. Text: the river band, about 57-70 % down the frame. Flash: low.
- `org-night-drive.milk` — a rainy night drive on a city highway seen through the windshield.
  Out-of-focus red tail-lights of cars ahead (a lead car in our lane, others further off that
  drift and change lanes), oncoming white headlights flaring past on the left with a short
  local glare, two rows of sodium streetlights sweeping from the vanishing point to the top
  corners, a soft city skyline and glow on the horizon, wet road reflections, and a dark
  dashboard edge. On the glass, beads of rain lens the lights; a wiper sweeps an arc and the
  beads grow back. Bass and the song's energy set the driving speed (integrated `q27`), the
  wiper rate (`q28`) and the oncoming traffic (`q29`); an onset brightens the brake lights and
  the drops; mids swell the bokeh a little. Idle keeps driving slowly. The dark sky above the
  centre of the road is left clear for one line of words. Flash: low.
- `org-neon-street.milk` — a wet city street at night after rain, at eye height, looking down the
  middle of the road to a hazy vanishing point. Rows of buildings on both sides with lit windows
  (warm, a few cool), shop fronts, neon tubes along the shop fronts and tall neon blade signs with
  abstract bars (no letters), streetlamps every 25 m, and a few distant tail lights and headlights.
  The road is the hero: the whole scene is mirrored in it, smeared into long vertical streaks on
  the rough asphalt and sharp in the puddles, where rings spread from falling drops. Light rain
  falls in three depths, lit by whatever is behind it. The camera dollies slowly forward along an
  integrated clock (`q7`, faster with the song's energy) and the street loops seamlessly every
  14 km. An onset spreads ripples faster, deepens the reflections and lifts the neon a little;
  one sign in four buzzes on the beat. Idle: the rain, the dolly, the neon hum and the traffic keep
  going. The dark sky slot between the buildings is kept for words. Flash: low.
- `org-storm-skyline.milk` — a city skyline at night seen across dark water in a thunderstorm.
  Three depths of towers (hazy far, mid, near silhouettes) with varied widths and roofs (flat,
  stepped, slanted, pyramid, a few spires), scattered and banded lit windows that change one at a
  time over minutes, blinking red rooftop beacons and a line of shore lamps. Above, a heavy cloud
  deck lit orange from below by the city rolls sideways. The water reflects the skyline as soft
  rippling streaks. Rain falls in three slanted layers and in sheets. Lightning: on a strong onset
  (at most one per 1.8 s) a patch of cloud lights blue-white with a double re-strike decay, and
  about half the time a thin branching bolt runs down to the skyline, behind the towers and
  reflected in the water. Each beat also lights a small, faint patch of distant cloud. Bass rolls
  the clouds faster (integrated clock `q27`), energy and bass level thicken the rain (`q28` clock
  for the fall), and the bass level swells the city glow and the windows. Idle: clouds roll, rain
  falls, a faint distant strike every few tens of seconds. Words sit in the sky between the deck
  and the tower tops. Flash: low (lightning is local and refractory; flash area 0.00 on three songs).
- `org-starry-lake.milk` — a clear night far from the city. The Milky Way rises from the left
  horizon and arches over the top of the frame: a broad soft glow, a warm core low on the left,
  dark dust rifts, and dense fine stars of several brightnesses and slight colour. Stars have a
  soft core about one pixel per 1080 lines (two at 4K), so they survive encoding. Below it: a
  hazy mountain range, a black pine treeline, a small flickering campfire on the far shore, a
  faint green airglow band and a warm light dome low on the right. A still lake mirrors all of
  it, with a fine ripple and the campfire's streak. The sky swings slowly about a point above the
  frame (about 5 min period; energy pushes it through an integrated clock), so stars drift a pixel
  or so a second and the arch never leaves the frame. On an onset, at most one shooting star
  every 8 s (also one every 40 s when idle); the bass sends an elliptical ripple across the lake
  (refractory 1.4 s, also one every 18 s when idle); treble deepens the twinkle; the beat swells
  the stars and the band a little. The ridge shape comes from projectM's noise texture, so it
  changes each time the preset loads. Words sit in the dark sky under the arch. Flash: low.
