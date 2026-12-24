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

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `display: flex`, `flex-direction: row \| column` | Supported | `HorizontalLayout` / `VerticalLayout` |
| `flex-direction: row-reverse \| column-reverse` | Supported | Reverses emitted child order |
| `gap`, `row-gap`, `column-gap` (1/2-value) | Supported | `spacing` (axis-specific fallback on `VerticalLayout`/`HorizontalLayout`) |
| `justify-content: start \| flex-start \| center \| end \| flex-end \| space-between \| space-around \| stretch` | Supported | Native layout `alignment` |
| `justify-content: space-evenly` | Approximated | Mapped to `space-around` + `info` diagnostic |
| `align-items` / `align-self` | Approximated | `vertical-alignment` on row `Text`; cross-axis layout wrapper on other children |
| `flex`, `flex-grow`, `flex-basis` | Supported | `horizontal-stretch` / `vertical-stretch` and `preferred-width` / `preferred-height` |
| `flex-shrink` (custom values other than `0`/`1`) | Approximated | Preserved via `info` diagnostic (no direct Slint shrink ratio) |
| `order` | Supported | Stable child reordering by integer `order` |
| `flex-wrap: wrap \| wrap-reverse` | Approximated | `GridLayout` when children have `%` basis/width; otherwise `HorizontalLayout` + `info` diagnostic |

## CSS Grid

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `display: grid` | Supported | Native `GridLayout` |
| `grid-template-columns`, `grid-template-rows` (`fr`, `px`, `minmax`, `auto`, `repeat(N, ...)`) | Supported | Per-cell `horizontal-stretch`/`vertical-stretch`, `width`/`height`, `min-width`/`min-height` |
| `repeat(auto-fit \| auto-fill, minmax(...))` | Approximated | Fixed column count inferred + `info` diagnostic |
| `grid-column`, `grid-row`, `*-start`, `*-end` (`k`, `span N`, `start / end`, `1 / -1`) | Supported | 0-based `row`, `col`, `rowspan`, `colspan` with auto-placement cursor |
| Responsive `grid-template-columns` in `@media` | Supported | Reactive ternary `row:`, `col:`, `colspan:` bindings |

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
| `flex-direction` flip (`row` <-> `column`) across `@media` | Supported | Single `GridLayout` with reactive `row:`/`col:` bindings |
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
| `overflow` / `overflow-x` / `overflow-y` (`hidden`, `scroll`, `auto`) | Supported | `clip: true` or `ScrollView` wrapper |
| Mixed-axis overflow (`overflow-x: hidden; overflow-y: auto`) | Approximated | `ScrollView` with `viewport-width: self.visible-width` + `info` diagnostic |
| `opacity`, `visibility: hidden \| visible` | Supported | Mapped to `opacity` and `visible` |

## HTML Elements & Inputs

- **Containers**: `body`, `div`, `section`, `main`, `header`, `footer`, `nav`, `article`, `aside`, `search`, `hgroup`, `address`, `form`, `figure`, `dl`, `dd`, `blockquote`, `menu`, `details`, `dialog`, `picture`, `map`, `ruby`, `slot` — **Supported**
- **Text**: `h1`-`h6`, `p`, `span`, `label`, `dt`, `figcaption`, `caption`, `summary`, `output`, `strong`, `b`, `em`, `i`, `cite`, `dfn`, `var`, `small`, `sub`, `sup`, `rt`, `q`, `abbr`, `time`, `data`, `bdi`, `bdo`, `code`, `kbd`, `samp`, `pre` — **Supported**
- **Decorated**: `u`, `ins`, `s`, `del`, `mark` — **Approximated**
- **Composite**: `a` (`open-link` callback), `ul`/`ol`/`li`, `select`/`option`/`optgroup`, `fieldset`/`legend`, `table`/`thead`/`tbody`/`tfoot`/`tr`/`th`/`td` — **Supported**
- **Widgets & Media**: `button`, `textarea`, `progress`, `meter`, `img`, `hr`, `br`, `input` (`text`, `email`, `url`, `tel`, `search`, `password`, `checkbox`, `radio`, `range`, `number`, `button`, `submit`, `reset`, `image`, `date`, `time`, `datetime-local`, `month`, `week`, `color`, `file`, `hidden`) — **Supported / Approximated** (see `inputs.json` for `info` notes)
- **Unsupported**: `svg`, `canvas`, `audio`, `video`, `iframe`, `fencedframe`, `embed`, `object`, `math`, `area` — **Unsupported** (`warning` diagnostic + comment)
