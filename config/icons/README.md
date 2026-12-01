# Your icons

Any PNG, WebP or SVG with transparency dropped in this folder appears in the icon picker of the
bouncing-icons overlay (Tune panel, or key `I`). The shape is taken from the image's alpha channel
(an image without transparency is keyed against the colour of its corners), turned into a distance
field and coloured by the look, so only the outline matters: use a plain, solid silhouette.
Holes in the shape are kept.

SVG files need `rsvg-convert` (librsvg) on the machine that runs the engine. Scripts in an SVG are
not run and references to other files or to the network are not followed. A file over 8 MB or
over 16 million pixels, or an SVG that takes more than three seconds to draw, is skipped and the
default shape is used.

Everything in this folder except this file is git-ignored. This is where your own
logo you have the rights to goes; none is shipped with the project. A file named `default.png` (or `.webp`, `.svg`) is the default icon.
