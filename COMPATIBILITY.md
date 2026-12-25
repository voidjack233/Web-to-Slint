# Compatibility Matrix

Actual implemented support in `web_to_slint` (`HTML + CSS -> IR -> Slint AST -> .slint`).

Legend:
- **Supported**: Direct native Slint translation.
- **Approximated**: Functional translation using Slint equivalents (with explicit `info` diagnostic where fidelity differs).
- **Unsupported**: Emits comment and `warning` diagnostic.

## CSS Box Model & Units

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `width`, `height`, `min-*`, `max-*` | Supported | Native Slint sizing properties on `Rectangle` / element |
| `padding`, `padding-{top,right,bottom,left}` (1/2/3/4-value) | Supported | Native layout padding properties |
| `margin`, `margin-{top,right,bottom,left}` (1/2/3/4-value) | Approximated | Wrapped in `VerticalLayout` with `padding-*` (outer layout/grid/condition props hoisted) |
| `margin-left: auto; margin-right: auto` | Approximated | Wrapped in `HorizontalLayout { alignment: center; }` |
| Single-side `margin-left: auto` / `margin-right: auto` (flex row) | Supported | Inserts `Rectangle { horizontal-stretch: 1; }` spacer |
| `box-sizing: border-box` | Supported | Matches Slint default sizing |
| `box-sizing: content-box` | Supported | Adjusts static `px` `width`/`height` with padding and border widths |
| Units: `px`, `rem`, `em`, `pt`, unitless `0` | Supported | Normalized to `px` using root/parent/current font size |
| Units: `vw`, `vh` | Supported | Emitted as `root.width * k` / `root.height * k` |
| `border-radius: 50%` | Supported | Emitted as `min(self.width, self.height) / 2` |
| `calc(A +/- B)` | Approximated | Single binary `+`/`-` expression; `%` mapped to `parent.width`/`parent.height` |

## Flexbox

`web_to_slint` targets Slint 1.19.1's native `FlexboxLayout` (Taffy-backed) when wrapping, reverse directions, `align-content`, distinct row/column gaps, or responsive `flex-direction` changes are needed, and retains the simpler `HorizontalLayout` / `VerticalLayout` otherwise (using Slint 1.19.1's native `cross-axis-alignment`, `cross-axis-self-alignment`, `layout-order`, and `space-evenly` support on all three).

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `display: flex` | Supported (Exact) | `FlexboxLayout`, `HorizontalLayout`, or `VerticalLayout` |
| `display: inline-flex` | Supported (Exact) | Shrinks to fit along parent main axis (`*-stretch: 0`) unless explicit size/`flex-grow` is set |
| `flex-direction: row \| column` | Supported (Exact) | `HorizontalLayout`/`VerticalLayout` (or `FlexboxLayout` when combined with other flex features) |
| `flex-direction: row-reverse \| column-reverse` | Supported (Exact) | Native `FlexboxLayout` `flex-direction` (DOM order preserved) |
| `flex-wrap: nowrap \| wrap \| wrap-reverse` | Supported (Exact) | Native `FlexboxLayout` `flex-wrap` (`no-wrap` emitted explicitly because Slint defaults to `wrap`; static `wrap` omitted as default) |
| `flex-flow` | Supported (Exact) | Expanded to `flex-direction` and `flex-wrap` |
| `gap`, `row-gap`, `column-gap` (1/2-value) | Supported (Exact) | `spacing` on box layouts; `spacing`, `spacing-horizontal`, `spacing-vertical` on `FlexboxLayout` |
| `justify-content: start \| flex-start \| center \| end \| flex-end \| space-between \| space-around \| space-evenly \| stretch` | Supported (Exact) | Native `alignment` (including native `space-evenly`) |
| `align-items` / `align-self` (`stretch`, `start`, `flex-start`, `end`, `flex-end`, `center`, `auto`) | Supported (Exact) | Native `cross-axis-alignment` / `cross-axis-self-alignment` (no wrapper layouts; `auto` only on `align-self`) |
| `align-items: baseline` / `align-self: baseline` | Approximated | Mapped to `start` + `info` diagnostic (Slint `CrossAxisAlignment` has no `baseline`) |
| `align-content` (`stretch`, `start`, `end`, `center`, `space-between`, `space-around`, `space-evenly`) | Supported (Exact) | Native `FlexboxLayout` `cross-axis-line-alignment` (`info` diagnostic when container does not wrap) |
| `flex`, `flex-grow` | Supported (Exact) | Container `alignment: stretch` (or `cond ? stretch : start` when growth is conditional, avoiding Taffy's all-zero-stretch fallback) + child `horizontal-stretch` / `vertical-stretch` |
| `flex-basis` (`px` / `%`) | Supported (Exact) | Static lengths -> `preferred-width` / `preferred-height`; `%` -> `width`/`height` (when `flex-grow: 0`) or `min-width`/`min-height` (when `flex-grow > 0`) |
| `flex-shrink: 0 \| 1` | Approximated | `0` pins `min-*` to static `flex-basis` when unset; Taffy shrinks uniformly down to `min-*` |
| `flex-shrink` (custom values other than `0`/`1`) | Approximated | Uniform shrinking in Slint/Taffy + `info` diagnostic (no per-item shrink ratio) |
| `order` (static & responsive) | Supported (Exact) | Native `layout-order` on `FlexboxLayout`, `HorizontalLayout`, and `VerticalLayout` |
| `margin-left: auto` / `margin-top: auto` (2-child flex container) | Supported (Exact) | Collapsed to `alignment: space-between` (with responsive fallback to `start` when cleared); 3+ children use stretch spacer `Rectangle` |
| Responsive `flex-direction` flip with wrapping descendant | Approximated | Lowered to `GridLayout` with reactive `row`/`col` + `info` diagnostic (works around Slint 1.19.1 column `FlexboxLayout` not propagating width to wrapping child `FlexboxLayout` during vertical `LayoutInfo`) |
| Flexible column (`flex-grow > 0`) text wrapping | Supported (Exact) | Sets `min-width: 0px` and defaults direct non-`nowrap`/`pre` `Text` children to `wrap: word-wrap` |

**Known Slint 1.19.1 Flexbox Limitations:**
- Per-item `flex-grow`, `flex-shrink`, and `flex-basis` do not exist as Slint properties; `flex-shrink` ratios cannot be weighted per item.
- `baseline` alignment is not exposed by `CrossAxisAlignment`.
- Column `FlexboxLayout` (static or dynamic) does not propagate its width to a wrapping child `FlexboxLayout` when computing its own vertical `LayoutInfo` (mitigated automatically with a `GridLayout` fallback when a direction-flipping container contains a wrapping descendant).
- `FlexboxLayout` `alignment: stretch` treats all children as `flex-grow: 1` when every child has `stretch == 0` (mitigated by emitting `cond ? stretch : start` for conditional growth).

## CSS Grid

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `display: grid` | Supported (Exact) | Native `GridLayout` |
| `grid-template-columns`, `grid-template-rows` (`fr`, `px`/`rem`/`em`/`pt`, `%`, `auto`, `min-content`, `max-content`, `repeat(N, ...)`) | Supported / Approximated | Per-cell sizing on `GridLayout`: `fr` weights normalized by `max_fr` (working around Slint 1.19.1's `stretch <= 1.0` clamp) with `min-width: 0px` and `preferred-width: 0px` for equal/shrinkable columns; `%` uses `width`/`height: N%` (Slint lowers to `min_percent`/`max_percent`); `rem`/`em`/`pt` normalized to `px`; bracketed line names skipped |
| `minmax(min, max)` & `fit-content(X)` | Approximated | Static `px` min/max mapped to `min-*`/`max-*`/`preferred-*`; `minmax(min, Xfr)` uses normalized stretch with `min` floor; `%` bounds inside `minmax()` approximated via `preferred-*` (Slint rejects `%` on `min-*`/`max-*`) |
| `repeat(auto-fit \| auto-fill, ...)` | Approximated | Fixed column count inferred (`1..=4`) + `info` diagnostic |
| `grid-auto-rows`, `grid-auto-columns` | Supported / Approximated | Applied cyclically to implicit tracks beyond explicit templates |
| `grid-auto-flow` (`row`, `column`, `dense`, `row dense`, `column dense`) | Supported (Exact) | Placement algorithm packs along row/column axis and backfills gaps in `dense` mode |
| `gap`, `row-gap`, `column-gap`, `grid-gap`, `grid-row-gap`, `grid-column-gap` | Supported (Exact) | Native `spacing`, `spacing-vertical`, `spacing-horizontal` on `GridLayout` |
| `grid-column`, `grid-row`, `*-start`, `*-end` (`k`, `span N`, `start / end`, `1 / -1`, negative lines) | Supported (Exact) | 0-based `row`, `col`, `rowspan`, `colspan` with auto-placement cursor |
| Responsive grid templates, auto tracks, auto-flow & child placement in `@media` | Supported (Exact) | Reactive ternary `row:`, `col:`, `colspan:`, `rowspan:`, and merged track-sizing properties (converting mixed fixed/flexible tracks to `min-*`/`max-*`/`preferred-*`/`*-stretch`) |
| Multi-word text inside grid cells | Supported | Defaults non-`nowrap`/`pre` multi-word `Text` leaves inside grid cells to `wrap: word-wrap` so shrunk columns wrap instead of overflowing borders |
| `justify-content`, `align-items`, `align-content`, `justify-items`, `place-items`, `grid-template-areas`, `subgrid` | Unsupported | Stripped from `GridLayout` (not supported by Slint `GridLayout`) + `info` diagnostic |

## HTML Tables

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `table`, `thead`/`tbody`/`tfoot`, `tr`, `th`, `td` (`colspan`/`rowspan`) | Supported | Native `GridLayout` + `Row` + `Rectangle` cells with side-border dividers and padding |
| `border-collapse: collapse` | Supported | Suppresses default inter-cell `spacing: 4px` (collapses to `0px`) |
| `table-layout: fixed` | Approximated | Gives un-sized cells `min-width: 0px; preferred-width: 0px; horizontal-stretch: 1` for equal/shrinkable columns |
| Table cell text wrapping | Supported | Multi-word direct text cells default to `wrap: word-wrap` (unless `white-space: nowrap` or `pre`) so narrow viewports (e.g. `390px`) wrap instead of overflowing |

**Remaining Grid & Table Limitations:**
- Slint `GridLayout` has no independent row/column track sizing API or grid-container alignment (`justify-content`, `align-items`, `align-content`).
- `repeat(auto-fit/auto-fill, ...)` uses a static inferred column count rather than dynamic viewport-width track reflow.
- `grid-template-areas` and `subgrid` are not implemented.
- `%` bounds inside `minmax()` cannot be emitted on Slint `min-*`/`max-*` and are approximated via `preferred-*`.
- Row-axis `fr` tracks only emit `preferred-height: 0px` when the grid container has a definite CSS `height` to avoid collapsing auto-height rows.

## Inheritance & Custom Properties

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| Inherited properties (`color`, `font-size`, `font-weight`, `font-family`, `font-style`, `letter-spacing`, `text-align`, `white-space`, `visibility`) | Supported | Propagated down the IR tree; own declarations and element defaults take precedence |
| `inherit` and `initial` keywords | Supported | Resolved during style computation |
| `:root` & element `--*` custom properties, `var(--name, fallback)` | Supported | Case-sensitive resolution with nested fallbacks, cycle guard, and `warning` on unresolved vars |

## Responsive Media Queries

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `@media (max-width / min-width / max-height / min-height: ...)` | Supported | Reactive `root.width`/`root.height` ternary bindings |
| `@media (prefers-color-scheme: dark \| light)` | Supported | Reactive `Palette.color-scheme` bindings |
| Combined conditions with `and` (`screen and (...)`) | Supported | Joined with `&&` |
| `display: none` toggled in `@media` | Supported | Conditional element `if cond : Element { ... }` |
| `flex-direction` flip (`row` <-> `column`) across `@media` | Supported / Approximated | Native `FlexboxLayout` reactive `flex-direction:`; lowers to `GridLayout` with reactive `row:`/`col:` + `info` diagnostic when a descendant wraps (Slint 1.19.1 column `FlexboxLayout` height-for-width limitation) |
| Unsupported features (e.g., `print`, `orientation`) | Unsupported | Emits `warning` diagnostic |

## Positioning

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `position: absolute` (`top`/`right`/`bottom`/`left`) | Supported | Extracted as sibling overlay inside parent `Rectangle` with `x`/`y` (and `width`/`height` for opposing edges) |
| `position: fixed` | Approximated | Treated as `absolute` relative to parent container + `info` diagnostic |
| `position: relative` with offsets | Supported | Flow `Rectangle` wrapper with inner `x`/`y` offset |
| `position: sticky` | Approximated | Rendered in normal flow + `info` diagnostic |
| `z-index` | Supported | Mapped to Slint `z` |

## Typography, Backgrounds, Borders & Overflow

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `color`, `font-size`, `font-weight` (`bold`/`normal`/numeric), `font-style`, `letter-spacing` | Supported | Native `Text` properties |
| `font-family` | Supported | Quoted primary font name |
| `text-align`, `vertical-align`, `text-overflow: ellipsis \| clip`, `white-space` | Supported | Native `Text` alignment, `overflow`, and `wrap` |
| `text-transform: uppercase \| lowercase \| capitalize` | Supported | Applied to text content at conversion time |
| `text-decoration: underline \| line-through` | Approximated | Wrapped with 1px `Rectangle` line |
| `line-height` | Approximated | Emits `info` diagnostic (no direct Slint equivalent) |
| `background`, `background-color` | Supported | Solid colors |
| `linear-gradient(...)`, `radial-gradient(...)` | Supported | Translated to `@linear-gradient(...)` / `@radial-gradient(...)` |
| `box-shadow` (single outer shadow) | Supported | Mapped to `drop-shadow-{offset-x,offset-y,blur,color}` |
| `box-shadow` (`inset` / multiple shadows) | Approximated | `info` diagnostic (first outer shadow used for multiple) |
| `border`, `border-width`, `border-color`, `border-radius` (1/2/3/4-value) | Supported | Native `Rectangle` properties |
| `border-top/right/bottom/left` | Approximated | Synthesized docked edge divider `Rectangle`s |
| `border-style: dashed \| dotted \| double` | Approximated | Rendered solid + `info` diagnostic |
| `overflow` / `overflow-x` / `overflow-y` (`hidden`, `scroll`, `auto`) | Supported | `clip: true` or `WebScrollView` (clipping viewport + `TouchArea` wheel/drag overlay scrollbars with no layout shift, boundary wheel propagation to parent containers, resize offset clamping) |
| `overflow: auto` vs `overflow: scroll` | Supported | `auto` uses `ScrollBarPolicy.as-needed` (hidden when content fits); `scroll` uses `ScrollBarPolicy.always-on` (track shown, thumb hidden when content fits) |
| Mixed-axis overflow (`overflow-x: hidden; overflow-y: auto`) | Approximated | `WebScrollView` with `content-width: self.visible-width` and `horizontal-scrolling-enabled: false` + `info` diagnostic |
| `scrollbar-width` (`thin` \| `none`), `scrollbar-color`, `::-webkit-scrollbar*` | Supported | Mapped to `WebScrollView` scrollbar size, radius, track, thumb, hover, and active properties (sensible defaults preserved) |
| `opacity`, `visibility: hidden \| visible` | Supported | Mapped to `opacity` and `visible` |

## Shared Slint Helper Components

Emitted inline when used so generated `.slint` files stay self-contained:
- `WebButton` — `Rectangle`-backed styled button with hover background, padding, and `clicked` callback
- `WebTextInput` — `Rectangle`-backed single-line `TextInput` with placeholder, focus colors, and clipping
- `WebSelect` — `Rectangle`-backed dropdown with `PopupWindow` item list and `selected` callback
- `WebProgress` — `Rectangle`-backed progress bar with `fill-color` and clamped `[0, 1]` width
- `WebScrollView` — clipping viewport + `TouchArea` scroll container (avoids `Flickable` boundary wheel-swallow) with overlay scrollbars, configurable track/thumb/dimension properties, boundary-aware wheel propagation, consistent overflow threshold (`> 1px`), and resize offset clamping

## HTML Elements & Inputs

- **Containers**: `body`, `div`, `section`, `main`, `header`, `footer`, `nav`, `article`, `aside`, `search`, `hgroup`, `address`, `form`, `figure`, `dl`, `dd`, `blockquote`, `menu`, `details`, `dialog`, `picture`, `map`, `ruby`, `slot` — **Supported**
- **Text**: `h1`-`h6`, `p`, `span`, `label`, `dt`, `figcaption`, `caption`, `summary`, `output`, `strong`, `b`, `em`, `i`, `cite`, `dfn`, `var`, `small`, `sub`, `sup`, `rt`, `q`, `abbr`, `time`, `data`, `bdi`, `bdo`, `code`, `kbd`, `samp`, `pre` — **Supported**
- **Decorated**: `u`, `ins`, `s`, `del`, `mark` — **Approximated**
- **Composite**: `a` (`open-link` callback), `ul`/`ol`/`li`, `select`/`option`/`optgroup`, `fieldset`/`legend`, `table`/`thead`/`tbody`/`tfoot`/`tr`/`th`/`td` — **Supported**
- **Widgets & Media**: `button`, `textarea`, `progress`, `meter`, `img`, `hr`, `br`, `input` (`text`, `email`, `url`, `tel`, `search`, `password`, `checkbox`, `radio`, `range`, `number`, `button`, `submit`, `reset`, `image`, `date`, `time`, `datetime-local`, `month`, `week`, `color`, `file`, `hidden`) — **Supported / Approximated** (see `inputs.json` for `info` notes)
- **Unsupported**: `svg`, `canvas`, `audio`, `video`, `iframe`, `fencedframe`, `embed`, `object`, `math`, `area` — **Unsupported** (`warning` diagnostic + comment)
