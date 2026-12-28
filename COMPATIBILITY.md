# Compatibility Matrix

Actual implemented support in `web_to_slint` (`HTML + CSS -> IR -> Slint AST -> .slint`).

Legend:
- **Supported**: Direct native Slint translation.
- **Approximated**: Functional translation using Slint equivalents (with explicit `info` diagnostic where fidelity differs).
- **Unsupported**: Emits comment and `warning` diagnostic.

## Native Window Constraints

Browser viewports are owned by the browser frame and can shrink to arbitrary sizes while scrolling content. Native desktop windows require explicit sizing semantics so they open at a sensible initial size, remain interactively resizable, and do not collapse below usable dimensions.

### Defaults & Precedence

`web_to_slint` applies native `Window` size constraints strictly in this priority order:

1. **Explicit developer configuration** (`WindowConstraints` in Python API or CLI flags) — highest priority; passing `None` (`none` in CLI) explicitly disables a single constraint even if CSS sets it.
2. **Applicable root-level CSS constraints** (`min-width`, `min-height`, `max-width`, `max-height` on `<body>`) — `auto`, intrinsic keywords, `%`, and `root.width`/`root.height` are ignored on `Window`.
3. **Translator defaults** (when `use_defaults=True`):
   - `min-width: 320px`
   - `min-height: 240px`
   - `max-width`: unrestricted (omitted)
   - `max-height`: unrestricted (omitted)

Window constraints are emitted **only** on the root `Window` component — never on child layouts or components — and source `@media` breakpoints are left unchanged. If resolved `min-*` exceeds `max-*`, the translator emits a `warning` diagnostic.

### Configuration Examples

Standard desktop app (uses defaults `320x240`, respects `<body>` CSS constraints):
```bash
python3 -m web_to_slint.cli example/index.html app.slint
```

```python
from web_to_slint import compile_file
result = compile_file("example/index.html")
```

Custom minimum/maximum constraints:
```bash
python3 -m web_to_slint.cli app.html app.slint --min-width 640px --min-height 480px --max-width 1920px
```

```python
from web_to_slint import WindowConstraints, compile_file
result = compile_file(
    "app.html",
    window_constraints=WindowConstraints(min_width=640, min_height=480, max_width=1920),
)
```

Compact app / widget / floating toolbar (override or disable defaults):
```bash
# Override for a compact floating toolbar
python3 -m web_to_slint.cli toolbar.html toolbar.slint --min-width 180px --min-height 40px

# Keep CSS <body> constraints, disable 320x240 defaults
python3 -m web_to_slint.cli widget.html widget.slint --no-default-window-constraints

# Disable both defaults and CSS <body> constraints
python3 -m web_to_slint.cli widget.html widget.slint --no-window-constraints
```

```python
from web_to_slint import WindowConstraints, compile_html

# Disable only min-height (keep default min-width: 320px)
compile_html(html, window_constraints=WindowConstraints(min_height=None))

# Keep CSS <body> constraints without 320x240 defaults
compile_html(html, window_constraints=WindowConstraints(use_defaults=False))

# Completely unconstrained
compile_html(html, window_constraints=WindowConstraints.unconstrained())
```

### Browser Viewport vs Native Window Differences

- Root CSS `width`/`height` on `<body>` maps to Slint `preferred-width`/`preferred-height` (initial window size) so the window remains interactively resizable instead of locking to a fixed size.
- Responsive `<body>` sizing rules inside `@media` are ignored with an `info` diagnostic because `root.width`/`root.height` are inputs to media queries, not outputs.
- When descendants reference `root.width`/`root.height` (`@media` or `vw`/`vh`), the root body layout is decoupled (`x: 0px; y: 0px; width: 100%; height: 100%;`) to prevent Slint binding loops.

## CSS Box Model, Intrinsic Sizing & Units

| Feature | Status | Slint Translation / Notes |
| --- | --- | --- |
| `width`, `height`, `min-*`, `max-*` | Supported | Native Slint sizing properties on `Rectangle` / element; conflicting fixed `width`/`height` alongside `min-*`/`max-*`/stretch converts to `preferred-*` |
| `min-content` (horizontal `width`/`preferred-width`/`flex-basis`) | Approximated | Emits `preferred-width: 0px; horizontal-stretch: 0` (hugs Slint's minimum content width, e.g. longest word for wrapping `Text`) |
| `max-content` (horizontal `width`/`preferred-width`) | Approximated | Emits `horizontal-stretch: 0` + `info` diagnostic (Slint has no non-shrinking `max-content` keyword) |
| `fit-content` / `fit-content(X)` | Approximated | `fit-content` emits `horizontal-stretch: 0`; `fit-content(Xpx)` emits `max-*: Xpx` (`rem`/`em`/`pt` normalized); `fit-content(X%)` emits `preferred-*: X%` + `info` diagnostic (Slint rejects `%` on `max-*`) |
| `auto` / `none` on sizing props | Supported | Literal keyword omitted so Slint computes intrinsic sizing |
| `min-content` / `max-content` / `fit-content()` on `min-*`/`max-*` | Unsupported | Omitted + `info` diagnostic (no Slint keyword equivalent) |
| Percentage `height` inside indefinite-height parent | Approximated | Treated as `auto` (omitted) + `info` diagnostic (matches CSS §10.5); `100%` inside definite-height parent or `VerticalLayout` stretch is preserved |
| `<img>` HTML `width`/`height` attributes | Supported | Applied as `px` fallback when CSS does not declare `width`/`height` (placed on outer `Rectangle` when surface-wrapped) |
| `object-fit: contain \| cover \| fill \| none` | Supported | Mapped to Slint `Image.image-fit` (`contain`, `cover`, `fill`, `preserve`) |
| `padding`, `padding-{top,right,bottom,left}` (1/2/3/4-value) | Supported | Native layout padding properties |
| `margin`, `margin-{top,right,bottom,left}` (1/2/3/4-value) | Approximated | Wrapped in `VerticalLayout` with `padding-*` (outer layout/grid/condition props hoisted) |
| `margin-left: auto; margin-right: auto` | Approximated | Wrapped in `HorizontalLayout { alignment: center; }` |
| Single-side `margin-left: auto` / `margin-right: auto` (flex row) | Supported | Inserts `Rectangle { horizontal-stretch: 1; }` spacer |
| `box-sizing: border-box` | Supported | Matches Slint default sizing |
| `box-sizing: content-box` | Supported | Adjusts static `px` `width`, `min-width`, `max-width`, `height`, `min-height`, and `max-height` (including `@media` overrides) with padding and border widths |
| Units: `px`, `rem`, `em`, `pt`, unitless `0` | Supported | Normalized to `px` using root/parent/current font size (including inside `fit-content(...)` and Grid track templates) |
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
| `grid-template-columns`, `grid-template-rows` (`fr`, `px`/`rem`/`em`/`pt`, `%`, `auto`, `min-content`, `max-content`, `repeat(N, ...)`) | Supported / Approximated | Per-cell sizing on `GridLayout`: `fr` weights normalized by `max_fr` (working around Slint 1.19.1's `stretch <= 1.0` clamp) with `min-width: 0px` and `preferred-width: 0px` for equal/shrinkable columns (skipped when cell declares explicit `width`/`min-width`); `%` uses `width`/`height: N%` (Slint lowers to `min_percent`/`max_percent`); `rem`/`em`/`pt` normalized to `px`; bracketed line names skipped |
| `minmax(min, max)` & `fit-content(X)` | Approximated | Static `px` min/max mapped to `min-*`/`max-*`/`preferred-*`; `minmax(0, Xfr)` sets `min-*: 0px; preferred-*: 0px`; `minmax(auto \| min-content, Xfr)` omits `min-*: 0px` to preserve the intrinsic minimum floor; `%` bounds inside `minmax()` approximated via `preferred-*` (Slint rejects `%` on `min-*`/`max-*`) |
| `repeat(auto-fit \| auto-fill, ...)` | Approximated | Fixed column count inferred (`1..=4`) + `info` diagnostic |
| `grid-auto-rows`, `grid-auto-columns` | Supported / Approximated | Applied cyclically to implicit tracks beyond explicit templates |
| `grid-auto-flow` (`row`, `column`, `dense`, `row dense`, `column dense`) | Supported (Exact) | Placement algorithm packs along row/column axis and backfills gaps in `dense` mode |
| `gap`, `row-gap`, `column-gap`, `grid-gap`, `grid-row-gap`, `grid-column-gap` | Supported (Exact) | Native `spacing`, `spacing-vertical`, `spacing-horizontal` on `GridLayout` |
| `grid-column`, `grid-row`, `*-start`, `*-end` (`k`, `span N`, `start / end`, `1 / -1`, negative lines) | Supported (Exact) | CSS Grid §8.5 multi-pass explicit placement ordering (row+col -> row -> col -> auto) emitted as 0-based `row`, `col`, `rowspan`, `colspan` |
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

**Remaining Grid, Table & Intrinsic Sizing Limitations:**
- Slint `GridLayout` has no independent row/column track sizing API or grid-container alignment (`justify-content`, `align-items`, `align-content`), and clamps per-cell `*-stretch` to `<= 1.0` (worked around by normalizing `fr` weights by `max_fr`).
- `repeat(auto-fit/auto-fill, ...)` uses a static inferred column count rather than dynamic viewport-width track reflow.
- `grid-template-areas` and `subgrid` are not implemented (`info` diagnostics emitted).
- `%` bounds inside `minmax()` and `fit-content(%)` cannot be emitted on Slint `min-*`/`max-*` and are approximated via `preferred-*`.
- Row-axis `fr` tracks only emit `preferred-height: 0px` when the grid container has a definite CSS height (excluding `auto`, `min-content`, `max-content`, `fit-content`, and indefinite `%`).
- `max-content` tracks/elements use `horizontal-stretch: 0` and can still shrink under extreme overflow; Slint has no non-shrinking `max-content` constraint without risking binding loops.
- `box-sizing: content-box` adjusts static `px` box lengths (`width`, `height`, `min-*`, `max-*`) and `@media` overrides, but not percentage or `calc()` dimensions.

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
| `position: absolute` (`top`/`right`/`bottom`/`left`) | Supported | Placed in a sibling overlay outside managed layout flow. Percentage insets resolve against the containing overlay parent. Opposing insets can determine size. |
| `position: fixed` | Approximated | Uses a viewport-relative overlay layer at the component root, with window dimensions passed through reusable components. Stacking still follows Slint component boundaries. |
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
- **Unsupported**: `canvas`, `audio`, `video`, `iframe`, `fencedframe`, `embed`, `object`, `math`, `area` — **Unsupported** (`warning` diagnostic + comment); `svg` is supported for inline paths/shapes and local `<use>` sprites (see Phase 4 below)

---

## Vanilla JavaScript (Opt-In, Phase 2)

JavaScript translation is **disabled by default** so existing static HTML/CSS compilation remains unchanged. Enable it explicitly with:

- Python API: `compile_html(..., enable_js=True)`, `compile_file(..., enable_js=True)`, `translate(..., enable_js=True)`
- CLI: `python3 -m web_to_slint.cli input.html output.slint --enable-js`

### Optional Parser Dependencies

Only `web_to_slint/javascript/script_ast.py` imports Tree-sitter (lazily):

- `tree-sitter>=0.23,<0.26` (validated on `0.25.2`)
- `tree-sitter-javascript>=0.23,<0.26` (validated on `0.25.0`)

Declared under `[project.optional-dependencies].javascript` in `pyproject.toml`. Static HTML/CSS compilation does not import or require Tree-sitter. Input JavaScript is **never executed** at compile time, and remote scripts / `node_modules` are never fetched.

### Declarative JavaScript Mapping Registry (Phase 2.1)

JavaScript translation rules live under `web_to_slint/mappings/javascript/` and are loaded by `web_to_slint/javascript/registry.py` via `importlib.resources` (included in `pyproject.toml` package data):

- `operators.json` — unary, update, arithmetic, comparison, operand-returning logical, ternary, and assignment operators
- `dom.json` — `document` & element-scoped queries, `getAttribute`, `textContent`, `value`, `checked`, `disabled`, `className`, `classList`, `style.*`, and explicit unsupported DOM APIs
- `events.json` — `click`, `input`, `change`, `DOMContentLoaded`, `Event.preventDefault`, `Event.target.{value,checked}`
- `strings.json` — `.length` (`.character-count`), `trim`, `toLowerCase`, `toUpperCase`, `includes`, `startsWith`, `endsWith`, `replaceAll`, `String()`
- `arrays.json` — `forEach((item, index) => ...)`, static indexing, `.length`, typed reactive array mutation (`push`, `unshift`, `pop`, `shift`, supported `splice`), static folding, and explicit unsupported array pipelines (`Array.from`, runtime `sort`, `reduce`)
- `objects.json` — static object member access, static & dynamic-key static dictionary dispatch, and explicit unsupported reflection/mutation APIs
- `math.json` — `Math.min`, `max`, `abs`, `floor`, `ceil`, `round`
- `browser.json` — `console.*` (non-blocking info), `history.replaceState`/`pushState` (non-blocking skipped warning), `window.location.*`, `setTimeout`/`setInterval` (async continuation guard), `Date`, `fetch`

Each entry declares `operation`, `receiver_type`, `args`, `return_type`, `overloads`, `strategy`, `handler`, `status` (`exact` | `approximate` | `unsupported`), and `limitations`.

### JavaScript Feature Matrix

| Category | Feature | Status | Notes |
|---|---|---|---|
| **Variables & Types** | `let` / `var` / `const` literals, static `const` objects/arrays, typed mutable structs/arrays & inference (`int`, `float`, `string`, `bool`, `struct`, `[T]`) | Supported | `const` scalars → `private property`; `let`/`var` scalars → `in-out property`; `const` object/array literals support compile-time lookups & finite dictionary dispatch; typed mutable `let`/`var` objects & arrays lower to native Slint structs/models (see Phase 5 below) |
| **Operators & Expressions** | `+`, `-`, `*`, `/`, `%`, `==`/`===`, `!=`/`!==`, `<`, `<=`, `>`, `>=`, `&&`, `\|\|`, `!`, unary `-`, ternary `?:`, `++`, `--`, `+=`, `-=`, `*=`, `/=` | Supported / Approximated | Type-aware JS truthiness (`""` and `0` falsy) in conditions; `&&`/`\|\|` preserve operand-returning & short-circuit semantics for matching value types; `int / int` promotes to float division `((a * 1.0) / b)`; `%` lowers to `Math.mod(a, b)`; Slint `int` is signed 32-bit; unsupported operands propagate `IRUnsupportedExpr` and never emit invalid `if ("" ...)` conditions |
| **Strings & Helpers** | Template literals `` `${x}` ``, `.length`, `toLowerCase()`, `toUpperCase()`, `includes()`, `startsWith()`, `endsWith()`, `replaceAll()`, `trim()`, `String(x)`, `Math.min/max/abs/floor/ceil/round` | Supported / Approximated | `.length` lowers to `.character-count`; `includes(q)` uses `(q == "" \|\| s.replace-all(q, "") != s)` on dynamic strings; static `trim()` folds exactly at compile time while dynamic `trim()` is **approximated** (collapses whitespace-only strings to `""` and preserves surrounding whitespace on non-empty text, emitting an `info` diagnostic) because Slint 1.19.1 has no native trim builtin |
| **Objects & Dictionaries** | Static `const` object/array literals, member access, static indexing, dynamic-key dictionary lookup (`DATA[key]`) | Supported | Static keys fold at compile time; dynamic string keys over static dictionaries lower to finite `if / else if` dispatch chains |
| **Functions** | Simple `function` declarations, arrow functions, nested helper calls, early-return guards (`if (!x) return;`), single-expression return inlining | Supported | Preserves lexical scope & caller-evaluated static arguments/DOM refs; recursive calls emit a `warning` diagnostic |
| **Control Flow** | `if` / `else`, sequential statements, block-local `const` snapshots | Supported | Local `const` values depending on mutable state (including `IRCallExpr`/`IRTemplateExpr`/`IRIndexExpr`) are snapshotted into private scratch properties to preserve sequential JS evaluation order |
| **Modules & Scripts** | Inline `<script>`, local external `<script src="...">`, local relative ES module `import` / `export` | Supported | Missing files, bare specifiers, remote URLs, and circular imports emit `warning` diagnostics |
| **DOM Queries** | `document.getElementById`, document & element-scoped `querySelector`/`querySelectorAll`, ternary DOM guards, DOM aliases, static `getAttribute()`, `.forEach((el, idx) => ...)`, `for..of` | Supported / Approximated | Static string selectors resolved against the IR tree (strict descendants for element-scoped queries); `forEach` works at top level and inside actions/helpers with compile-time index parameter; duplicate IDs and unmatched selectors warn |
| **Events** | `addEventListener("click" \| "input" \| "change", fn)`, `event.preventDefault()` | Supported | `e.target.value` / `e.target.checked` map cleanly to Slint event parameters; `<a>` click listeners replace the existing `TouchArea` handler directly instead of stacking a duplicate overlay |
| **DOM Reads & Mutations** | `el.textContent`, `input.value`, `select.value`, `checkbox.checked`, `el.disabled` | Supported / Approximated | Alias- and helper-aware pre-scan resolves `textContent` mutation targets by DOM identity (handling alias chains, passed element arguments, nested helpers, forward calls, and lexical shadowing) so earlier reads stay reactive while unmutated nodes fold statically; editable `value`/`checked` use two-way `<=>` bindings; `WebSelect` syncs `value` in `selected(val)` without altering `helpers/select.slint`; native widgets bind `enabled: !disabled`; custom `WebButton` dims `opacity` and guards `clicked` without altering `helpers/button.slint` |
| **Dynamic Classes** | `el.classList.add`, `remove`, `toggle(cls[, force])`, `contains(cls)`, static `el.className = ...` | Supported / Approximated | Exact CSS specificity & cascade matrix for up to 3 overlapping toggled classes (including descendant selectors such as `.nav-link.active .nav-dot`); `className` assignments resolve changing classes at compile time once all assignments on a node are collected |
| **Dynamic Styles** | `el.style.display`, `visibility`, `color`, `background`/`backgroundColor`, `borderColor`, `borderWidth`, `borderRadius`, `opacity`, `width`, `height`, `min/maxWidth`, `min/maxHeight`, `fontSize` | Supported / Approximated | `style.display = cond ? "" : "none"` simplifies directly to conditional `if` visibility (`Row` inside `GridLayout` for `<tr>`); `style.visibility` maps to `visible` |
| **Lifecycle & Diagnostics** | `DOMContentLoaded` unwrap, deduplicated `source:line:col` diagnostics, async timer partial-mutation guard | Supported / Approximated | Repeated warnings from the same source span (e.g. inside `forEach`) are emitted once; handlers whose synchronous mutations depend on an unsupported `setTimeout()` callback to restore state are skipped cleanly to prevent stuck UI |
| **PulseUI Benchmark Status** | Sidebar nav, date range selector, live search filtering work natively | Partial | `+ New Report` (destructured params, `createElement`/`innerHTML`/`prepend`, `Date`, `setTimeout`), sortable account table (`let sortState`, `Array.from`/`sort`/`appendChild`, regex `replace`, `style.cursor`, `.title`), `history.replaceState`, and `window.location.hash` remain explicitly unsupported with clean deduplicated diagnostics |
| **Unsupported** | `async`/`await`, `fetch`, `Promise`, `innerHTML`, `createElement`/`prepend`/`appendChild`/`remove`, `setTimeout`/`setInterval`, `Date`, `history.*`, `window.location`, `localStorage`, `eval`, `try`/`catch`, `switch`, `while`, `for(;;)`, `for..in`, `class`, regex, `new`, `Array.from`, arbitrary runtime `sort`/`map`/`filter`/`reduce` | Unsupported | Explicit deduplicated `warning` diagnostic with `source`, `line`, and `column` |

## React, JSX, TSX & Production Bundle Translation (Phase 3, Opt-In)

Phase 3 adds a dedicated, framework-isolated `web_to_slint/react/` frontend with a shared parser- and bundle-agnostic `ReactAppModel` that lowers into the existing Reactive IR (`compile_ir()` → `SlintConverter` → `Optimizer` → `Emitter`). Enable it explicitly via `--enable-react` or `compile_file(..., enable_react=True)` / `compile_html(..., enable_react=True)`.

### Optional Dependencies

- Base install (`beautifulsoup4>=4.12`): static HTML/CSS only (no Tree-sitter imported).
- `[javascript]` extra (`tree-sitter`, `tree-sitter-javascript`): vanilla JS, React JSX (`.jsx`/`.js`), and React production bundles.
- `[react]` extra (adds `tree-sitter-typescript`): full TypeScript and TSX (`.ts`/`.tsx`) support.

### React Feature Matrix

| Category | Feature | Status | Notes |
|---|---|---|---|
| **Syntax & Modules** | JSX elements, self-closing tags, `<>...</>` fragments, React JSX whitespace collapsing, TSX type annotations (`interface`, `type`, `useState<T>`, `as`, `!`, `import type`), local ES module imports/exports, CSS & asset imports | Supported | `tree-sitter-typescript` is lazily imported only for `.ts`/`.tsx` files |
| **Asset Resolution** | Root-relative URLs (`/assets/...`, `/icons.svg#...`), Vite `public/` fallback, relative imports, `@image-url(...)` output-relative paths | Supported | Strictly contained within `web_root` / `public_dir` (never reads host filesystem `/`); escapes and missing files emit `warning` diagnostics; dynamic `src` unwraps surface-wrapped `Rectangle` → `Image` |
| **Components & Props** | Functional components (`function`, arrow, `export default`), destructured props with defaults/aliasing, single `props` object param, independent per-instance state, `IRCallbackHandler` callback params, `children` (`@children`), derived `const` values | Supported | Props typed via TS annotations → call-site inference → default values (fallback `string` with `info`); CSS descendant selectors across component boundaries are not resolved across standalone Slint `component` scopes |
| **State Semantics** | `useState()` render-time snapshots, queued functional updaters (`prev => ...`), mixed value + updater calls, conditional branches, early `return` guards, nested helper calls, callback snapshot ordering, cross-state swaps | Supported | Branches merge symbolically via `IRTernaryExpr` (no premature flush); acyclic updates flush in reverse dependency order; cycles (e.g. `setA(b); setB(a);`) allocate a private scratch snapshot state |
| **React Memo** | Top-level `useMemo` declarations, pure scalar/struct/nullable values, destructuring, imported calculations, chained memos | Supported subset | Private Slint bindings cache values and watch render inputs. Inline dependency arrays require literals or stable value paths that cover reactive captures. Event handlers capture used memo values before observable effects. |
| **React Effects** | Top-level `useEffect` with `[]` or inline scalar dependencies, synchronous local state synchronization, native queued updates | Supported subset | Mount captures are prepared during component initialization and committed on a one-shot native timer. One change callback per component dispatches eligible effect bodies in declaration order. |
| **JSX Conditionals** | `{cond && <El/>}`, `{a \|\| b}`, `{cond ? <A/> : <B/>}`, early `if (cond) return <A/>;`, literals (`0`, `""`, `null`, `undefined`, `true`, `false`) | Supported | Preserves React child rendering: numeric `0` renders `"0"` (`info` diagnostic), `""`/`null`/`undefined`/booleans render nothing; unknown-type `&&`/`\|\|` warns instead of coercing |
| **Events & Controlled Inputs** | `onClick`, `onChange`, `onSubmit` (wires descendant submit buttons & input `accepted(text)`), `e.preventDefault()`, direct pass-through (`<=>`), transformed inputs (one-way + `edited(text)` snapback), callback-driven child inputs, read-only controlled inputs & checkboxes | Supported | Validated with real Slint 1.19.1 keyboard/click/reset runtime tests; `e.stopPropagation()` emits `info` (no DOM bubbling equivalent) |
| **Styling & Lists** | Dynamic `className` (ternary, template literal, `.filter().join()`), component-local CSS cascade (including descendant selectors), inline `style={{ ... }}` (camelCase → kebab-case, `px` vs unitless), static/typed `.map((item, idx) => <El key={...}>)` | Supported | Object arrays synthesize `IRStruct` definitions; dynamic grid repeaters reuse the existing wrapping `FlexboxLayout` fallback |
| **Production Bundles** | Vite 8/Rolldown/Rollup/esbuild React bundles (`react`, `react-dom/client`, `react/jsx-runtime`, `createElement`, `StrictMode`, `Fragment`, inlined anonymous components, effectively-constant `var` arrays/objects) | Supported | Structural AST fingerprinting (zero hardcoded minified names); `var` declarations undergo reassignment, property/index mutation, mutating-method, alias, and escape analysis before promotion to immutable constants; unrecognized top-level bundle code warns |
| **Deferred / Unsupported** | `useLayoutEffect`, `useRef`, `useContext`, `useCallback`, custom hooks, class components, Portals, `Suspense`, `{...props}` spread, render props, arbitrary runtime collection `sort`/`reduce`/`filter`/`map` transforms | Deferred / Unsupported | Emits explicit source-located diagnostics; never silently discarded or miscompiled |

### Memo and derived collections

Slint 1.19.1 evaluates pure bindings lazily and tracks property reads. React compares dependencies with `Object.is`. Translation preserves the result for supported pure value computations. Incomplete dependency coverage, dynamic dependency arrays, cycles, side effects, and uses of JavaScript reference equality are diagnosed. React cache identity and evaluation timing are outside this value model. [Slint evaluation and purity](https://docs.slint.dev/latest/docs/slint/reference/language/evaluation-and-purity/) · [React useMemo](https://react.dev/reference/react/useMemo)

Scalar memo expressions can read a typed model's length. Model-valued memo results, runtime array indexing with JavaScript out-of-bounds behavior, and general runtime transforms are unsupported. Existing Slint repeaters can express a row projection or a per-row display predicate when a separate derived collection is unnecessary. Slint's Rust `ModelExt` offers reactive `MapModel`, `FilterModel`, and `SortModel` adapters. An adapter for captured filter or sort criteria would need explicit invalidation, and JavaScript's mutating `sort()` requires ownership and snapshot handling beyond a sorted view. [Slint arrays and models](https://docs.slint.dev/latest/docs/slint/reference/property-types/arrays-and-models/) · [Slint 1.19.1 ModelExt](https://docs.rs/slint/1.19.1/slint/trait.ModelExt.html)

### Passive effect scheduling

Supported setups synchronously queue updates to local scalar, nullable, or non-model struct state. A setup can capture render-time props, state, and memo values and can use supported pure expressions and imported functions. The dependency array explicitly controls rescheduling. An empty array runs once per mounted instance. Int, bool, string, and nullable versions of these types use native value comparisons. Collections, object identity, and floating-point dependency comparisons are diagnosed.

The compiler prepares pure mount update values in `init` and commits them together on a self-stopping Slint timer. Dependency-driven effects use one native `changed` callback and compare the latest dependencies against the last snapshot. Multiple property changes before the queue drains coalesce. The same state update analysis used for React event handlers preserves the pre-update render snapshot and functional updater order. Browser paint timing, React development Strict Mode replay, effects on every render, external callback effects, asynchronous work, feedback cycles, and non-empty cleanup are outside the supported subset. [React useEffect](https://react.dev/reference/react/useEffect) · [Slint callbacks](https://docs.slint.dev/latest/docs/slint/reference/language/callbacks/) · [Slint Timer](https://docs.slint.dev/latest/docs/slint/reference/timer/)

### Cadence validation and limits

Cadence's TSX source and Vite production bundle both generate output that passes `slint-viewer --check` with Slint 1.19.1. TSX shorthand fragments retain their children, including the sidebar shell. Viewport-dependent padding and grid sizing use the actual window dimensions to avoid intrinsic sizing cycles. Positioned overlays and their scrollable content can size against the viewport independently of the managed layout.

- The sidebar shell can render, but its dynamic project rows, task counts, and selection state are incomplete. Cadence's Lucide icons are also missing from the translated UI. The source uses external React icon components, and the bundled form uses dynamic SVG construction beyond the supported static SVG subset.
- Cadence's imported reducer with module captures fails source translation. The bundled reducer also has unsupported dispatch actions. Task and project mutations and their resulting state updates remain incomplete.
- Runtime keyed lookups and collection selectors for project counts and visible tasks remain unsupported. These selectors require model-valued memo results and runtime collection operations such as mapping, filtering, and sorting.
- Browser persistence through `localStorage`, window keyboard listeners, delayed updates with timer cleanup, and JavaScript date and locale formatting remain unsupported. Translation diagnostics accompany the generated output, so native compilation verifies that Slint accepts the UI and bindings.

## Slint and Rust target

The `slint-rust` target compiles React UI to Slint and application transactions to Rust. It accepts a TSX/JSX entry, source HTML, or a supported React production bundle. The default `slint` target and the existing `compile_file` and `translate` APIs still produce standalone Slint. A materialized `filter().map()` declaration requires `slint-rust`.

```sh
python3 -m web_to_slint.cli src/App.tsx --target slint-rust --out-dir generated
```

Python callers use `compile_bundle(entry_path, output_dir=...)`. The result provides the typed allocation plan, artifact texts, and diagnostics. Call `result.write()` to publish the artifact directory. The destination must be new. Compilation errors raise `web_to_slint.target_allocation.TargetError` with diagnostics and leave the destination unwritten.

| Artifact | Role |
| --- | --- |
| `ui.slint` | Exported `App`, native bindings and repeaters, typed snapshot and event callbacks |
| `rust/mod.rs` | Public `attach(&ui::App)` entry point |
| `rust/logic.rs` | Owned state, pure functions, collection derivation, and state transitions |
| `rust/bridge.rs` | Native event connections, per-instance transaction ordering, boundary conversions, and snapshot publication |
| `manifest.json` | Interface version, root, property and callback names, types, state owners, and referenced assets |
| `assets/` | Local images referenced by the generated Slint UI, copied with stable content-based names |

Use Slint 1.19.1 for the host's `slint` and `slint-build` crates. The usual `build.rs` can call `slint_build::compile("generated/ui.slint")`. Include the resulting Slint types in a Rust module named `ui` alongside the generated Rust module. For a crate that already compiles a different UI, call `slint_build::compile_with_output_path` for the generated entry, include that file from `OUT_DIR` in its own `ui` module, and register the returned paths with `cargo:rerun-if-changed`.

```rust
use slint::ComponentHandle;

mod ui {
    slint::include_modules!();
}
#[path = "../generated/rust/mod.rs"]
mod generated;

fn main() -> Result<(), slint::PlatformError> {
    let app = ui::App::new()?;
    generated::attach(&app).expect("attach the generated application once");
    app.run()
}
```

Attach once per `App` instance on the Slint UI thread before showing it. A second attachment returns an error even if the host has changed the view's readiness flag. The generated bridge reserves its attachment and dispatch callbacks and the snapshot setter. The host can read the snapshot through the generated getter. Slint exposes the snapshot as an input property so Rust can publish it, and its `rows` model rejects edits. The count and empty flag are computed from those same projected rows and published together in one property assignment. Updates replace the immutable model, so retained snapshots keep their previous rows. Same-valued criterion writes and unrelated Slint state changes preserve the current model.

Each component's callbacks own its Rust application state and hold a weak component handle. The bridge drains accepted events in FIFO order, including a submission made during publication. It releases its state borrow before publication. Slint's own callback semantics still apply to direct recursive invocation of the same native callback slot. Each transaction mutates a draft and commits only after successful evaluation. The draft shares its source vector until the first collection write. This adds an O(n) copy for a source edit. A rejected transaction reports the error and leaves the committed state and published model intact.

Declare collection results in the exported React root, directly or in a `useMemo` that returns the chain. Multiple chains can share an exclusively owned, dense `useState` array. A chain can also start from a dense literal or an earlier materialized list, and its callbacks can read earlier scalar or structured scan results. The compiler validates dependency order and diagnoses cycles and forward reads. Supported rows can contain strings, booleans, signed 32-bit integers, binary64 numbers, nullable values, and nested structs. Callbacks can read the element and its index in the current stage. Inline memo dependency arrays must cover the source and reactive captures. The manifest lists each result's snapshot fields and direct dependencies.

| Operation | Supported behavior |
| --- | --- |
| `filter()`, `map()` | Each stage completes in source order. Later callbacks see the new stage's indices. |
| `toSorted()` | Stable sort with a proven key order. The source list stays intact. Primitive rows can use JavaScript's default string order. |
| `sort()` | The same stable ordering on a provably fresh receiver, such as a literal, `[...rows]`, argument-free `slice()`, or a preceding `filter()` or `map()`. Sorting a shared receiver is diagnosed. |
| `find()`, `findIndex()` | First match in stage order. A miss returns tagged `undefined` or `-1`, respectively. |
| `some()`, `every()` | Short-circuit scans using predicate truthiness. Empty lists return `false` and `true`, respectively. |
| `reduce()` | Left-to-right fold with an explicit primitive or structured initializer and a callback that preserves its shape. Empty lists return the initializer. Checked integer addition, subtraction, and multiplication reject out-of-range results before publication. |

Numeric difference comparators must compare the same numeric field path on both rows. Supported relational comparators order matching numeric or string field paths and return zero on ties. A pure captured condition can switch the direction for the same key. String ordering uses UTF-16 code units, including for the default sort of primitive rows. Predicates use JavaScript truthiness for supported scalar and nullable values. Sparse arrays, arbitrary comparators, locale collation, default sorting of structured rows, callback side effects, and the callback's original-array argument are diagnosed.

Typed native events can change the criteria or perform supported collection replacements, appends, guarded removals, and row edits. Self-contained UI state stays in Slint. A transaction refreshes affected results in dependency order. Equal primitive scan results stop invalidation along that edge. Float-containing collections and their dependent projections use internal value equality, including projections whose output has only integer or string fields. The established integer-only collection path conservatively treats recomputed lists and structs as new values. Unaffected results retain their cached values and Slint model handles. The bridge publishes all updates through one snapshot write. A failed computation discards the draft state, including any results already recomputed in that transaction.

Read-only downstream stages can borrow rows from an intermediate filter after the filter finishes. Sorting still copies a borrowed input before rearranging it. Affected models are rebuilt. Incremental notifications and keyed row identity remain future work. Direct sorting inside setters, dynamic insertion, general structured aliasing, and browser operations remain outside this slice.

Root `useReducer(reducer, initialArg[, init])` declarations are also lowered into Rust-owned application state when the reducer and its reachable helpers are statically resolvable and pure:

- **Supported reducer & dispatch semantics:** Local and imported reducers, pure imported helpers, direct and lazy initialization, discriminated and dynamic `switch`/`if`/early-return branches, nested structured updates, immutable collection updates (`[...a, x]`, `.concat()`, `.filter()`, `.map()`, `.toSorted()`, fresh `.sort()`, `.slice()`, `.find()`, `.findIndex()`, `.some()`, `.every()`, `.reduce()`), 2-state and 3-state nullable payloads, sequential multi-dispatch ordering with render-snapshot payload capture, child-to-parent dispatch forwarding (wrapper callbacks and direct `dispatch` prop forwarding), dependent derived collections and hosted pure derived expressions with fine-grained struct-field invalidation, transactional rollback across multi-dispatch drafts, exact ECMAScript `trim()`, UTF-16 `.length`, Unicode `toLowerCase()`, and `replaceAll()` (`$$`, `$&`, `` $` ``, `$'`), and independent component instances.
- **Integer arithmetic & rollback:** Independent integer calculations keep checked `i32` operations and the existing truncated remainder behavior. Integer overflow, remainder by zero, and other transaction failures discard the draft. See Milestone B below for numeric expressions that use Rust `f64`.
- **Nullable struct-field narrowing:** Conditional nullish narrowing (`_ternary_scopes`) narrows direct identifiers and virtual/object bindings, not struct-field member reads (`ws.note !== null ? ws.note.trim() : ...`) or chained 3-state narrowing across `=== undefined` then `=== null` (use `??` or bind to a local variable first).
- **Rust-hosted `useEffect`:** `useEffect` hooks reading or writing Rust-hosted state or derived values are rejected (`effects or initialization that access Rust-owned state require hosted lifecycle scheduling`).
- **JavaScript reference equality:** User-authored `===`/`!==` on structs/arrays and non-scalar `switch` discriminants are explicitly diagnosed and never lowered to Rust structural `PartialEq`. Internal `PartialEq` on generated structs is used solely for change detection.
- **Other limitations:** Non-root reducers stay Slint-local. Non-pure/effectful/browser calls, unresolved functions, nested-`break` switch flow, spread/computed action objects, `String.prototype.replace()`, non-string `replaceAll()` replacements, incremental model notifications, and keyed row identity remain unsupported (with explicit diagnostics where applicable).
- **Current checkpoint validation (separate from historical baselines):** Against checkpoint `11bbdd35d1e6a48a6d840568bf1148f0cdadab7f`, the current checkpoint passes 253 Python tests, 9 native Cargo tests on Slint 1.19.1 (TSX source and real Vite production bundles, including `reducer_source`/`reducer_bundle` and `sem_source`/`sem_bundle`), and byte-identical standalone `--target slint` SHA-256 outputs for `login`, `pulseui`, `npmtesting` source/bundle, and `cadence` source/bundle (`cadence_dist`: `170700B`, 439 diagnostics). Historical artifacts (`ReactiveDemo` direct-IR fixture and the pre-Phase-5 31-test native suite) remain unavailable in the repository and are not claimed as passed.

### Native Environment Capability Foundation

The dual-target compiler tracks environment dependencies statically and emits `std`-only injectable Rust interfaces only when required by generated logic:

- **Static capability tracking & origins:** Transitive capability analysis walks functions, constants, initializers, reducers, event transactions, and derived computations (including recursive and mutually recursive graphs; unreachable helpers do not affect required capabilities). Capabilities explicitly distinguish ECMAScript origins (`clock`, `random`, `json`) from browser origins (`storage.read`, `storage.write`). For pure bundles, `rust/env.rs`, `attach_with_env`, and the `environment`/`capabilities`/`rust_dependencies` manifest fields are omitted; capability-using bundles record them in `manifest.json` (with `rust_dependencies` listing opt-in crates such as `serde`/`serde_json` only when used).
- **Injectable Rust environment interfaces:** Generated `rust/env.rs` provides `Clock`, `Random` (with `Checkpoint`/`checkpoint`/`restore`), `Storage`, `Environment`, `AppEnvironment<C, R, S>`, `SystemClock`, `FixedClock`, `SeededRandom` (SplitMix64 seeded with `RandomState`, `SystemTime`, and a monotonic atomic counter), `MemoryStorage`, `DefaultEnvironment`, `default_environment()`, and `PostCommitError`. Pure functions, pure events, `State::refresh`, and `State::view` never take an environment parameter. The existing `attach(&ui)` entry point is preserved and delegates to `attach_with_env(&ui, default_environment())`.
- **Purity & transaction guarantees:** Derived collections, hosted derived values, and Slint derived expressions (`useMemo`) must remain free of ambient capabilities to preserve authored React dependency semantics (no hidden clock-driven invalidation). Slint-owned state initializers, child components, props, and lifecycle actions cannot use ambient capabilities. Post-commit capabilities (`storage.write`) are rejected inside initializers and transactions. Failed `attach_with_env` initialization restores the PRNG checkpoint, registers no callbacks, and leaves the UI unattached and retryable. Failed transactions discard the draft state and restore the PRNG checkpoint. `Driver::run_post_commit` runs after snapshot `publish`, skips no-op (`Ok(None)`) and failed (`Err`) transactions, drops `RefCell` borrows before invoking hooks/error handlers so re-entrant `submit` and `set_post_commit` stay panic-free and FIFO-ordered, and reports `PostCommitError` without rolling back committed state.
- **Deferred APIs:** Full `Date`/calendar/timezone support (`jiff` evaluation), `Math.random()` and floating-point/timestamp representation, `JSON` lowering (`serde`/`serde_json` opt-in), persistent filesystem storage, timers, and browser APIs are not implemented in this foundation milestone.
- **Validation against `4f091bc`:** 264 Python tests OK, 14 native Cargo tests OK on Slint 1.19.1 (including `cap_env` deterministic injection, independent production PRNG seeding, failed-init retry cleanup, and FIFO post-commit reentrancy), 10/10 byte-identical pure dual-target bundle files (`ops` and `reducer`), and all 6 standalone `--target slint` outputs match `4f091bc` byte-for-byte (`login`: `1362B` / `d9684172...`, matching `tests/fixtures/login_card.slint` across default, `enable_js=False`, and `enable_js=True`; `pulseui`: `310544B` / `bde30dc9...`; `npmtesting_src`: `77471B` / `b5165ea2...`; `npmtesting_dist`: `77475B` / `ef00b7fc...`; `cadence_src`: `231571B` / `e34d1a7c...`; `cadence_dist`: `170700B` / `269f03ad...`). Earlier historical summary hashes/sizes for `login` (`5885B`) and `npmtesting` (`77263B`/`77267B`) do not match what `4f091bc` produces under identical inputs and compiler options.

### Numeric Backend Foundation (Milestone A)

The dual-target compiler includes a backend foundation for IEEE-754 `f64` numbers and internal `i64` timestamps, validated through direct typed IR fixtures (`compile_ir_bundle`). Milestone B enables this backend for the supported React frontend subset.

- **Checked `i32` compatibility restriction:** Provably integer-only expressions remain on checked signed 32-bit `i32` arithmetic (`checked_add`/`sub`/`mul`/`neg`/`abs`, `js_rem`) with transactional rollback on overflow/error. This is an intentional compatibility restriction for existing pure integer apps and is not full ECMAScript `Number` semantics.
- **Rust `f64` arithmetic & backward numeric promotion:** Expressions containing `float` operands, `/`, `**`, or targeting a `float` slot/local/function parameter propagate `expected=IRType.float()` backward across nested expressions, local bindings, `IRIndexExpr`, `IRCollectionExpr`, and function call boundaries, widening `i32` operands losslessly via `f64::from(...)` to avoid premature `i32` overflow. On-demand helpers implement `js_math_round`, `js_math_min`, `js_math_max`, `js_math_sign`, `js_pow` (handling `±1 ** ±Infinity -> NaN`), `js_is_integer`, `js_is_safe_integer`, `js_float_truthy` (`NaN` is falsy), and `js_float_to_string`.
- **Internal `int64` representation:** `IRType.int64()` maps to Rust `i64` strictly inside Rust state/locals/helpers (for future `Date` and millisecond timestamp support). Direct exposure of `int64` to Slint (including nested structs, lists, nullables, props, callbacks, constants, component members, and Slint functions) is rejected at compile time. Strictly Rust-internal `int64` states, structs, and constants are omitted from `ui.slint` and `W2sSnapshot` and must be converted explicitly via `int64.to_string`, `int64.to_float` (bounded to `±9_007_199_254_740_991`), or `int64.to_int` (checked `i32`).
- **Slint `f32` precision boundaries & feedback protection:** Slint 1.19.1 only supports `f32` (24-bit mantissa; exact integers up to `2^24`, ~38.9 s error on Unix millisecond timestamps, `"inf"`/`"-inf"` display formatting, and `+0.0 -> -0.0` property-update suppression). The bridge converts explicitly via `as f32` (Rust → Slint) and `f64::from` (Slint → Rust). Feeding lossy Slint `f32` projections back into authoritative Rust `f64` state is rejected at compile time across Rust-backed repeaters, derived aliases, child component callbacks, and tainted Slint states; non-float fields of float-containing structs remain allowed.
- **Equality & cache invalidation distinctions:** User-authored `===`/`!==` on `f64` uses IEEE-754 semantics (`NaN !== NaN`, `+0.0 === -0.0`). User-authored JS object/array reference identity remains rejected. Internal change detection uses `js_same_value_f64` (React `Object.is`: `NaN` equals `NaN`, `+0.0` differs from `-0.0`) and the separate `W2sCacheEq` trait for float-containing structs, `Option<T>`, `Nullable<T>`, and `Vec<T>` (which derive `Clone` only, not `PartialEq`).
- **Remaining stringification & transcendental differences (10,000-binary64 Node.js v22 oracle):** Across 10,000 reproducible SplitMix64 binary64 values (including `±0.0`, NaN payloads, `±Infinity`, subnormals, `±0.5`/`±1.5`, and `1e-6`/`1e21` threshold neighborhoods), `js_math_round`, `js_math_sign`, `js_math_min`, `js_math_max`, and `%` match Node.js v22 with 0 bit mismatches. `js_float_to_string` matches all special values and scientific-notation thresholds (`1e-6`/`1e21`) and round-trips every finite value back to exact `f64` bits, but differs on a small number of exact decimal midpoints (e.g., `...25` formatted as `.3` vs Node.js `.2`) because Rust's `std::fmt` shortest-decimal tie-breaking differs from ECMAScript's `Number::toString` specification. `js_pow` (`f64::powf` via platform libm) matches all special/sign cases within ≤ 1 ULP on finite results.
### Frontend Numeric Inference (Milestone B)

- **Literal and bound value types.** Decimal fractions, scientific notation, and larger integer literals are classified by their represented JavaScript Number value. Values exactly representable as an in-range signed integer retain checked integer compatibility. Negative zero, `NaN`, infinities, and the supported unshadowed `Number` and `Math` constants use binary64. A TypeScript `number` annotation supplies context for unresolved values. Concrete initializer, update, argument, and return evidence can narrow the type to `i32`.
- **React state and functions.** The dual-target frontend uses initializer and setter/dispatch evidence, including pure lazy initializers, functional setters, nested fields, nullable values, specialized action payloads, and imported helpers. Promotion follows numeric expression context inside an evaluation boundary. An independently evaluated integer local or function still performs its checked computation before a later conversion. Minification can fold such a computation away. The compiler cannot reconstruct the boundaries erased by that optimization.
- **Operators and builtins.** Floating-point arithmetic, division, remainder, exponentiation, numeric comparison and truthiness, and supported string conversion use Milestone A's Rust lowering. Supported numeric `Math` methods are `abs`, `min`, `max`, `floor`, `ceil`, `round`, `trunc`, `sqrt`, `sign`, and `pow`. The frontend supports `Number.isNaN`, `isFinite`, `isInteger`, and `isSafeInteger` without coercing nonnumeric inputs.
- **Target boundary.** Rust owns supported root floating-point state and precision-sensitive derived expressions. Numeric text is formatted before publication. Root UI projections and dependent results use the existing typed snapshot. Actions that read a hosted derived value use the committed Rust cache. Generated child callbacks keep concrete integer payloads as Slint `int`, including fields inside structs. A callback with an `f32` payload cannot feed a Rust transaction. Rust-to-Slint float projections use `f32` for native presentation.
- **Limits.** Precision-sensitive logic inside independently generated components, hosted effects, coercive numeric APIs, and unsupported Math, Date, JSON, storage, and browser operations remain outside the frontend subset. The inherited decimal midpoint and platform `powf` differences described above still apply. Standalone Slint retains its previous numeric behavior.

### Floating-point collections and reactivity (Milestone C)

- **Typed values.** Rust retains binary64 in list elements, nested records, and nullable values during transformations, scans, supported immutable updates, and reducer transitions. A fold can promote compatible numeric accumulator fields from its initializer and callback evidence. Nullable `find()` distinguishes a matched `null` from a miss. Root collection operations can depend on hosted scalar computations and earlier collection results.
- **Stable sorting.** Numeric key comparators preserve source order on ties, including signed zero and equal infinities. A numeric sort of two or more rows rejects selected keys containing NaN because their comparator behavior does not form a total order. Primitive default sorting uses JavaScript-style string keys and UTF-16 ordering, subject to Milestone A's decimal midpoint formatting difference. Nullable keys and unproven comparators require an explicit, supported key projection.
- **Cache invalidation and rollback.** Primitive float results compare with SameValue. Float-containing source or result structures compare with `W2sCacheEq`. Internal equality suppresses redundant recomputation and publication. JavaScript object and array reference equality remains diagnosed. The driver commits the draft state and caches together, then publishes a single Slint snapshot. Failed sorts or other computations discard the draft and preserve the prior snapshot and model handles. Embedded models in a state projection are published with their containing state. Materialized collection results have their own cache and revision.
- **Repeater callbacks.** The manifest identifies wrapped display models with `row_payload` and `row_revision` fields. Slint uses the payload for presentation, including `f32` fields. A callback that uses a row or its position carries that model’s index and revision to Rust, which checks both and retrieves the authoritative row from the committed cache. Revisions are scoped to a model and an application instance. An unchanged model keeps its revision. Old revisions and invalid indices reject the transaction. At the signed 32-bit revision limit, an update that would replace that model rolls back instead of wrapping the counter. Float row conditions and computations in JSX must be materialized in the Rust collection pipeline first. Component callback float payloads, dynamic insertion, and shared in-place sorting remain unsupported.

### Numeric Integration Validation (Milestone D)

- **Verified end-to-end scenarios.** Combined TSX source and real minified Vite production bundle fixtures (`numeric_integration`, compared step-by-step against Node.js v22) exercise imported helpers (`Math.round`, `trunc`, `sign`, `sqrt`, `pow`, `**`, `??`, backward `i32 -> f64` promotion, and checked `i32` overflow), discriminated `useReducer` state with lazy initialization and nullable nested structs, chained `useMemo` collections (`toSorted`, `filter`, `map`, `reduce`, `find`, `findIndex`, `some`, `every`, and an integer-only downstream projection), pure `useMemo` scalars captured in event handlers, lossless child callbacks inside and outside float repeaters, and independent Slint-owned UI state (`panelOpen`). End-to-end `f64` precision (`16777217.125` vs `16777217.25`, `±0.0`, `±Infinity`, `NaN`) is preserved throughout Rust while Slint projects `f32` (for example, `16777217.125_f64 as f32` rounds to `16777218.0_f32`).
- **Cache invalidation, rollback, and reentrancy.** Native tests verify SameValue (`-0 -> -0`, `NaN -> NaN`), `W2sCacheEq`, unrelated reducer field updates, and Slint-only state toggles preserve model handles and revisions, while `-0 -> +0` triggers invalidation. Multi-state failures (`NaN` sort key and checked `i32` overflow across reducer + `useState`) discard drafts completely, stale repeater revisions and out-of-bounds indices reject cleanly, and reentrant `Driver::submit` calls during snapshot publication drain in FIFO order while isolating independent app instances.
- **Environment capability interoperability & determinism.** A combined IR fixture (`num_cap`) verifies `FixedClock`, `SeededRandom`, and `MemoryStorage` injection alongside `f64` collections, revision-checked row callbacks, and strictly Rust-internal `int64` state (omitted from `ui.slint` and `W2sSnapshot`). `NaN` sort failures, out-of-range `int64.to_float` conversions, and stale row callbacks roll back drafts and restore the PRNG checkpoint while skipping `post_commit`; SameValue no-ops skip `post_commit`; `-0 -> +0` triggers `post_commit`; reentrant `submit` inside `post_commit` drains FIFO; and `PostCommitError` reports persistence failures without rolling back committed numeric/collection state. Ambient capabilities inside float collections or float `useMemo` expressions are rejected. Repeated compilation of both `numeric_integration` and `num_cap` produces byte-identical artifacts across every generated file.
- **Integration defects fixed in Milestone D.**
  - `rust/lower.py`: `_infer_simple_type` now handles `IRTernaryExpr` and `const` `field_path` references (and `expression()` resolves `const` `field_path` via `member()`), fixing float comparison typing on `(cond ? a : b).score === 0` and `(cond ? a : b).score === (cond ? b : a).score`.
  - `target_allocation.py`: fixed-point scan over all Rust-writing/numeric event handlers ensures pure `useMemo` scalars captured in `let`/`if` (not only direct `setState` args) are hosted in Rust; `collect_reads_in` now records `arg.field_path[:1]` when a forwarded `event` parameter carries a `field_path` instead of escalating to a whole-state dependency.
  - `react/react_types.py`: `_probe_reducer_updates` no longer lets caller `local_exprs` shadow reducer state/action parameter names in minified bundles, binds unresolved-but-present action fields to `IRUnsupportedExpr` instead of fabricating `undefined`, and probes model-valued `useMemo` bodies when the component has unresolved initializers or unannotated child interfaces (preserving `struct` numbering in `collection_ops`).
- **Validation against `2aa07b3`.** 289 Python tests OK, 29 native Cargo tests OK on Slint 1.19.1, 16/16 byte-identical regression baselines (`6` standalone `--target slint` outputs + `10` pure `i32` dual-target files for `ops` and `reducer`), and `graphify cycles` reports no circular import dependencies (`2613` nodes, `12403` edges).
- **Cadence `--target slint-rust` probe & remaining limitations.** Cadence remains non-compilable under `--target slint-rust` without modification (`cadence_src`: 164 warnings; `cadence_dist`: 357 warnings). Primary unsupported features are external `lucide-react` icon components (`32` src / `33` dist), `useEffect` browser/window/timer/cleanup APIs (`7` / `9`), `Date`/calendar helpers (`4` / `1`), nullable `aria-current`/`aria-describedby` bindings (`6` / `2`), non-fresh `subtasks` collection state (`3` src), `new Map(...)` (`1` / `1`), regex `.replace()` (`1` / `2`), `onKeyDown` (`1` / `1`), and escaping bundle `var` bindings (`2` dist); the remaining diagnostics (`~100+` src / `~300+` dist) cascade from unresolved reducer/state initialization into `.projects`/`.tasks`/`.filters`, `dispatch()`, and selector warnings. Inline nested struct action literals with untyped `null` fields still require flat typed action fields, and Rolldown-inlined comma-sequence expressions remain unsupported. `Date`/calendar, `Math.random()`, `JSON`, persistent storage, hosted `useEffect`, and browser APIs remain deferred.

#### Consolidated Native Environment APIs (`Date`, `Math.random`/Radix, `JSON`, `FileStorage`, Hosted `useEffect` & Timers)

Building on the capability foundation and numeric backend, `--target slint-rust` now supports general-purpose native Rust translation of five integrated environment runtime capabilities without introducing a JavaScript engine, browser runtime, or unneeded crate dependencies.

- **Capability-gated external Rust dependencies.** External crates appear in generated Rust code and `manifest.json` `rust_dependencies` strictly when required by reachable operations (verified by isolated offline `cargo check` builds per capability footprint):
  - **Pure Rust / UTC `Date` / `Math.random()` / `FileStorage` / `setTimeout` timers:** zero extra crates beyond `slint` (pure Rust stdlib + `slint::Timer`). Pure apps also omit `rust/env.rs` completely.
  - **`JSON.stringify()` / `JSON.parse()`:** `serde = { version = "1", features = ["derive"] }` and `serde_json = "1"`.
  - **Local-timezone `Date` operations (`getFullYear`, `setDate`, `getTimezoneOffset`, `toDateString`, local `new Date(y, m, ...)`, date-time ISO strings without explicit offset):** `jiff = "1"`.
- **JavaScript `Date` (`web_to_slint/rust/date.py`, `IRType.date()`).**
  - Supports `new Date()`, `new Date(ms)`, `new Date(isoString)`, `new Date(y, m[, d, h, min, s, ms])`, `Date.now()`, `Date.UTC(...)`, `Date.parse(...)`, UTC and local calendar getters/setters, `getTime()`, `valueOf()`, `getTimezoneOffset()`, `toISOString()`, `toDateString()`, `toUTCString()`, calendar arithmetic/overflow, and invalid `Date` (`NaN`) propagation (`toISOString()` throws/rolls back on invalid dates).
  - **Full ES262 `TimeClip` range for UTC:** All UTC construction, arithmetic, and ISO formatting/parsing (with timezone offsets applied before clipping) support the full ES262 `±8,640,000,000,000,000` ms range (years `-271821..=+275760`, including expanded `±YYYYYY` ISO years, negative timestamps, and leap years) using pure proleptic-Gregorian math with zero external crate dependencies.
  - **Local timezone range & DST semantics (`jiff = "1"`):** Local timezone operations resolve against `Clock::time_zone()` (injectable via `FixedClock::with_time_zone()` for deterministic testing; `TimeZone::system()` in production) using ES262-compatible `jiff::tz::Disambiguation::Compatible` for DST spring-forward gaps and fall-back ambiguous local times. Local timezone operations on timestamps or local years outside `jiff`'s supported `-9999..=9999` calendar range fail explicitly (`Err("local timezone operation outside jiff supported calendar range (-9999..=9999)")`) rather than wrapping or clamping silently.
  - **Ownership, aliasing, and unsupported `Date` features:** Only fresh, unaliased local `Date` variables initialized directly via `new Date(...)` support in-place setter mutation (`d.setUTCDate(...)`, `d.setDate(...)`, etc., including Vite-minified `return d.setUTCDate(...), d.toISOString()` comma-return pairs); mutating an aliased, conditionally selected, reassigned-from-alias, or parameter/shared `Date`, or exposing `Date` directly across the Slint UI boundary, is rejected at compile time. Outside the explicit UTC formatting subset below, `Intl` / `toLocale*String()` and non-ISO freeform `Date.parse()` formats emit explicit diagnostics. Pure UTC `Date` computations (without `Date.now()`, `new Date()`, or local timezone reads) remain pure and allowed inside `useMemo`, while ambient clock/local-TZ reads in `useMemo` are rejected to preserve authored React dependency semantics.
- **`Math.random()`, fractional radix conversion, and string/ID helpers (`web_to_slint/rust/radix.py`).**
  - `Math.random()` lowers to `env.random_mut().next_f64()` backed by a non-cryptographic SplitMix64 `SeededRandom` provider (`Random::checkpoint` / `restore` rolls back PRNG state on aborted transactions). `Math.random()` is explicitly **not** cryptographically secure and is rejected inside pure `useMemo` calculations.
  - `Number.prototype.toString(radix)` supports bases `2..=36` (rejecting out-of-range/non-finite radices at runtime like JS `RangeError`) across the full finite `f64` range from `Number.MIN_VALUE` (subnormals) up to `Number.MAX_VALUE`. Validated against Node.js v22 across 4,072 deterministic binary64 cases plus 288 extreme edge cases (`287/288` exact match; 100% exact for all integers `|x| <= 2^53`, all fractional/subnormal values, and all power-of-2 radices). For large non-safe integers (`|x| > 2^53`) in non-power-of-2 radices (e.g., `1e100` in base 36), the least-significant non-zero digit may differ by 1 ULP from V8/Node.js, within ECMAScript's implementation-approximated specification for non-base-10 radix conversion.
  - Also supports UTF-16 code-unit `String.prototype.slice()`, `padStart()`, `padEnd()`, `split(delim)`, and `Array<string>.join(delim)` in Rust-hosted logic (supporting ID generation expressions such as `Date.now().toString(36) + Math.random().toString(36).slice(2, 8)`).
- **Typed `JSON.stringify()`, `JSON.parse()`, and `try/catch` (`web_to_slint/rust/json.py`).**
  - `JSON.stringify(value)` preserves struct field declaration order, omits `undefined` / `undefined`-only optional fields, emits `null` for explicit `null` values, array `undefined` elements, and non-finite `f64` (`NaN`, `±Infinity`), and formats `-0.0` as `0`. Top-level `JSON.stringify()` on `undefined` or potentially `undefined` nullable values (`T | undefined`) is rejected at compile time because JavaScript returns `undefined` rather than a string. For extreme finite floats (`|x| >= 1e20` or `0 < |x| < 1e-4`), `serde_json` uses `ryu`'s scientific notation thresholds and omits `+` in positive exponents (`1e21` vs Node.js `1e+21`), while representing and round-tripping the exact same IEEE 754 `f64` value.
  - Typed `JSON.parse(raw)` uses a statically known target type (via TypeScript type annotation, `as T`, return type, or typed variable/sibling branch) and decodes strictly via `serde_json::Value`: missing required fields, omitted `T | null` fields, `null` in `undefined`-only fields, and incompatible JSON value types all fail explicitly without silent defaults or type coercion.
  - `try { ... } catch { ... }` intercepts only JavaScript-catchable runtime failures (`SyntaxError`, `RangeError`, `JSON` decode/encode errors, and `StorageError` inside hosted effects) and never swallows unrelated transactional or compiler-limit aborts (such as checked `i32` overflow, `jiff` `-9999..=9999` local range errors, `NaN` sort rollbacks, or Slint `MAX_ROWS` limits), which continue to abort and roll back the transaction. `JSON.stringify` replacer/space arguments, `JSON.parse` revivers, untyped `JSON.parse`, `try/finally`, and inspecting the caught exception binding emit explicit compile-time diagnostics.
- **Native persistent storage (`localStorage` and `FileStorage` in `web_to_slint/rust/env.py`).**
  - `localStorage.getItem(key)` is allowed in initialization and transactional logic; `localStorage.setItem(key, value)`, `removeItem(key)`, and `clear()` are strictly restricted to post-commit hosted `useEffect` blocks (rejected inside reducers/initializers/transactions).
  - `FileStorage` (std-only) validates `1..=64` ASCII `[A-Za-z0-9_-]` namespaces, stores all entries inside one length-prefixed UTF-8 `storage.w2s` file inside `<base_dir>/<namespace>/` (so arbitrary keys never become filesystem path segments), enforces regular-file checks and a 16 MiB read/write cap to reject FIFOs/devices and OOM payloads, rejects malformed/truncated files without clobbering them (recoverable via `clear()`), cleans up temporary files only when `create_new` succeeded, and limits `clear()` strictly to `storage.w2s`.
  - **Explicit security, durability, and concurrency boundaries:** User-space `symlink_metadata` + `canonicalize` checks reject symlinks and namespace escape paths on `<base_dir>`, `<namespace>`, and `storage.w2s`, but because pure Rust stdlib lacks portable directory-fd `openat2`/`O_NOFOLLOW` primitives, these checks do **not** eliminate kernel-level TOCTOU races against an untrusted local process concurrently modifying directories inside `<base_dir>`. Writes flush bytes via `file.sync_all()`, replace atomically via `rename()`, and attempt best-effort parent-directory `sync_all()` (parent-directory durability is not guaranteed across all filesystems). `FileStorage` assumes single-process ownership: `set_item`/`remove_item` perform unlocked read-modify-write followed by atomic replacement, so concurrent writers across processes follow last-writer-wins without cross-process advisory locks and can lose concurrent updates. Storage write failures surface through `PostCommitError` without rolling back already-committed application state.
- **Rust-hosted `useEffect`, timers (`setTimeout`/`clearTimeout`), and lifecycle cleanup (`web_to_slint/react/effect_model.py`, `web_to_slint/rust/dispatch.py`).**
  - Root-component `useEffect` hooks in `--target slint-rust` that use `localStorage`, `setTimeout`/`clearTimeout`, cleanup callbacks, `try/catch`, or Rust-owned dependencies are hosted natively in `Driver`.
  - **Dependency equality & cleanup guarantees:** Hosted dependency arrays require scalar or nullable-scalar values (`int`, `float`, `bool`, `string`, `int64`, `null`, `undefined`, and `nullable` thereof), where `SameValue` matches JavaScript `Object.is` exactly; non-scalar dependencies (`struct`, `list`, `date`, or `nullable` thereof) are explicitly rejected so structural equality never substitutes for observable JavaScript reference identity. Cleanup functions are restricted to timer cancellation and static storage operations (cleanups reading render-time `state`/`derived` values are rejected because prior-render closure snapshots are not captured).
  - **Ordering, overflow, and lifecycle safety:** Matches React's commit-phase order by running all due cleanups in declaration order before running all due setups in declaration order, and runs active cleanups on `Driver::drop`. `slint::Timer` callbacks are guarded by `Option<u64>` generation counters advanced with `checked_add(1)` (exhausting cleanly to `None` with an error report rather than wrapping) plus `Weak<Driver>` and `slint::Weak<ui::App>` (preventing stale timer firing, duplicate timers, reference cycles, and callbacks after application destruction), and timer dispatches execute through the FIFO `Driver::submit_with_ui` queue.
  - Missing dependency arrays, `setInterval`/`clearInterval`, `window.addEventListener`, `async` effect callbacks, and unsupported browser DOM/async APIs emit explicit compile-time diagnostics.
- **Validation against `b482621`.** 293 Python tests OK (including 5 isolated offline Cargo dependency-gating crates and diagnostic safeguards), 34 native Cargo tests OK on Slint 1.19.1 (covering `env_apis` TSX source + real Vite production bundle matched bit-for-bit against Node.js v22 under `TZ=America/New_York`, `FileStorage` namespace/symlink/traversal/malformed-file/temp-cleanup/independent-instance/persistence-failure tests, `jiff` out-of-range local TZ rejection, ISO offset `TimeClip` boundaries, `f64::MAX`/`Number.MIN_VALUE` radix edge cases, `try/catch` error-classification isolation, PRNG rollback, and `Driver` timer generation overflow + FIFO reentrant dispatch), 16/16 byte-identical regression baselines against `b482621`, and `graphify cycles` reports zero circular import dependencies.
- **Updated Cadence `--target slint-rust` probe.** Under `--target slint-rust`, Cadence's environment-dependent helpers `generateId()`, `getTodayIso()`, and `serializeWorkspace()` now translate with zero warnings. Cadence remains non-compilable overall (`cadence_src`: 164 diagnostics; `cadence_dist`: 357 diagnostics) due to remaining non-environment primary blockers: external `lucide-react` icon components (`32` src / `33` dist), `addDaysIso()` passing first-class `Number` to `.split('-').map(Number)` (which cascades into `createSeedState()` → `loadInitialState()` → reducer state/dispatch/effect diagnostics), dynamic runtime schema validation (`typeof`/`Array.isArray`/`Set`) in `deserializeWorkspace()`, locale-dependent `toLocaleDateString()` in `formatDueDate()`, `window.addEventListener('keydown', ...)` / `onKeyDown`, `new Map(...)`, regex `.replace()`, non-fresh `subtasks` collection state (`3` / `2`), nullable `aria-*` bindings (`6` / `2`), and standalone JSX `searchQuery.trim()`.

The native fixtures build from source and real Vite production bundles, then exercise both in a Cargo host beside an independent Slint UI. They compare published revisions with JavaScript reference traces. Run them with an existing Vite, React, and React DOM installation.

```sh
python3 tests/run_rust_backend_native.py --vite-node-modules /path/to/node_modules
```

### Advanced application initialization and integration

These features are available to Rust-hosted logic under `--target slint-rust`. The existing environment capabilities and standalone Slint path retain their output contracts.

- **Built-in callbacks and destructuring.** Collection stages recognize direct, unshadowed `Number`, `String`, `Boolean`, supported unary `Math` functions, and supported `Number` predicates. For example, `const [year, month, day] = iso.split("-").map(Number)` uses the existing native collection pipeline. Numeric string conversion handles ECMAScript whitespace, decimal/scientific notation, binary/octal/hex prefixes, signed zero, invalid inputs, and infinities. An empty split separator is supported when the resulting UTF-16 code units are representable as native strings. Calls through aliased built-ins or arbitrary function values remain unsupported.
- **Guarded JSON.** A local `JSON.parse` result used in recognizable structural checks can be inspected before projection. The existing `serde_json` capability represents JSON values and distinguishes missing fields from explicit null. Supported checks include primitive `typeof`, `Array.isArray`, `Object.hasOwn` with a string key, and `in` with a literal non-prototype key. Proven checks narrow subsequent paths through branches and early returns. A supported inline `filter` predicate can narrow rows for later `map` stages, including nested array projections. Unchecked conversion, prototype values, raw-value serialization, and mutation of inspected JSON remain outside the subset. The strict typed decoder still applies to direct typed decoding. A sibling fallback can supply a schema to a direct `return JSON.parse(...)` without constraining the inferred nullability of other return expressions.
- **Read-only local Map and Set.** `new Map(pairs)` accepts inline pairs or an inline pair-producing `.map`, with string keys and homogeneously typed non-nullable values. Supported observations are `get`, `has`, and `size`, with missing values represented as `undefined` and duplicate keys taking the last value. `new Set(list)` supports homogeneous string, boolean, or numeric keys with `has` and `size`, including SameValueZero for numeric membership. These are local Rust values. See the application-state section below for supported writes and dynamic Records. Iteration of Map and Set, reference equality, and direct Slint projection remain unsupported.
- **Structured collection conversion.** The Rust path can convert nested collection elements between compatible struct schemas by projecting each element. A typed branch can provide the element type for an empty array in the other branch. Rust-local structs can carry a null-only field as a unit value when no payload type survives bundling. Slint boundaries still require a typed nullable payload. Direct `rows[index].field` reads use checked lookup and throw a catchable JavaScript `TypeError` for a missing row. Existing collection ownership rules still reject shared in-place mutation and preserve Rust transaction boundaries.
- **Regular expressions and dates.** The native subset supports stateless anchored ASCII `.test()` with fixed-width literals and digit masks, plus global string replacement for runs of an ASCII character class and a matching one-character prefix/suffix pattern. Other patterns, flags, captures, and replacement tokens are diagnosed. `Date.toLocaleDateString("en-US", {month: "short" | "long", day: "numeric", timeZone: "UTC"})` uses the existing native UTC calendar. Localized collation, ambient timezone formatting, and general `Intl` remain outside the subset.
- **Presentation.** The dual-target path preserves short-circuit JSX rendering for supported nullable values, including the distinction between absent integers and a present zero in `&&`. Nullable accessibility attributes, external React icon components, keyboard handlers, and child effects that observe collection identity remain unsupported. The application-state section below describes the supported mixed-write subset.

The advanced integration fixture compiles its TSX source and real minified Vite output, then runs both against a Node.js trace in the Slint 1.19.1 Cargo host. The fixture covers malformed JSON fallback, guarded nested arrays, duplicate Map and Set keys, string-to-number conversion, regex replacement and testing, and leap-day formatting.

The Cadence initialization utilities passed a separate native host probe from both TSX and minified Vite output. The probe imports the existing seed and deserialization functions and checks seed fallback and persisted workspace restoration. The initialization checkpoint reported 131 TSX diagnostics and 261 production bundle diagnostics, down from 164 and 357 at `a561faa`.

### Application-state integration

- **Records and ownership.** Rust-local homogeneous string-keyed `Record` values support lookup, `Object.hasOwn`, `in`, `Object.fromEntries` from supported inline entries, and indexed writes and deletes on fresh locals. Structured field updates require fresh rows and a single direct field path. Runtime keys that would reach unsupported Object prototype behavior abort explicitly. Dynamic records are not exposed directly as Slint props or state.
- **Map, Set, and array writes.** Statement-level Map `set`, `delete`, and `clear`, Set `add`, `delete`, and `clear`, and array `push`/ `splice(start, deleteCount, ...items)` require a fresh, non-escaping local container. A fresh array copy can be edited and returned from a reducer while the input model retains its original ordering and contents. Mutation results used as values, shared containers, nested aliased rows, and evaluation through arbitrary callbacks remain outside the subset.
- **Selectors and ordering.** Typed array `for…of` supports lexical identifier bindings, nested loops, guarded statements, and local scalar accumulation. Minified comma, ternary, and logical statement forms work when their mutation leaves are supported. Strict primitive comparisons and stable member checks preserve supported nullable field values. Stable `localeCompare` sorting is limited to explicit `en-US` over strings of at most 128 ASCII digits, with optional `{numeric: true}`. The native comparator handles empty strings and leading-zero ties. Ambient locales, general collation, and arbitrary comparator code remain diagnosed.
- **Mixed state publication.** A supported Rust callback can end with literal boolean, integer, or string assignments to independent Slint-owned UI state. The generated snapshot records these fields under `ui_state` in the manifest. Slint-only handlers write them through the snapshot, and Rust success publishes the UI patch alongside application projections in a single snapshot assignment. Failed transactions publish neither. Hosted lifecycle observers, environment hooks, interleaved assignments, and unsupported dynamic UI updates are diagnosed.

The Cadence metrics and project-count selectors passed a separate Slint 1.19.1 host probe from TSX and minified Vite output. The application-state checkpoint reported 105 TSX and 184 bundle diagnostics.

### Component projections and reducer payloads

- **Own-property presence.** Presence-aware Rust structs store a separate bit for each optional property. A property read still yields `undefined` for a missing field. `Object.hasOwn` and object spread use the bit, so an omitted field leaves the earlier value intact, an own `undefined` overwrites it, and an own `null` remains null. Presence-aware construction evaluates entries left to right, even when a later field overwrites them. Typed JSON decoding initializes the bits from object membership. The subset uses typed, statically named fields. It does not provide general reflection or preserve arbitrary JavaScript property enumeration order.
- **Nested reducer payloads.** Direct literal payloads can retain nested null and undefined fields in Rust, and compatible immutable row updates preserve authoritative `f64` values. Reads of undeclared own data keys from exact inline action shapes can return `undefined`. A general typed component argument cannot supply arbitrary shape information or own-property presence to Rust.
- **Keyed component projections.** Root memoized Records and Maps can remain in Rust. A supported lookup with root-owned or closed inputs can publish a typed scalar or struct to a Slint component prop. Whole dictionaries, repeater-dependent lookups across the bridge, and object identity across component props remain unsupported.
- **Mixed state publication.** Terminal scalar UI patches can now use captured values, negation, and conditional choices in the supported transaction subset. Slint retains ownership and the bridge publishes a single snapshot after success. Functional updates that need to read the latest queued UI state, hosted lifecycle observers, and environment hooks remain outside this subset.
- **Locale and identity.** Ambient-locale comparators still require a compatible native collation provider. The compiler continues to diagnose them without applying the explicit `en-US` decimal subset as a fallback. Child effects with array or object dependencies still require explicit JavaScript reference identity tracking.

Full Cadence dual-target translation currently reports 99 TSX and 184 bundle diagnostics. An isolated native TSX probe applies Cadence’s actual `UPDATE_TASK` reducer, including a null due date and omitted subtasks. Its minified Vite counterpart reaches target allocation, where the state still has a null-only `lastDeleted` field without an inferred payload type. Remaining blockers include ambient collation and comparator chains, component-originated reducer payloads whose shapes are not exact, partial patches that can place `undefined` into a required field, and collection projection and identity across repeated child components. Keyboard events, external icons, and nullable accessibility attributes also remain open. Both standalone Cadence outputs continue to pass the Slint 1.19.1 native compilation check. The full application has no verified runtime translation.

## Modern CSS, Tailwind CSS v4, Vite & SVG (Phase 4)

Phase 4 upgrades the shared CSS engine, Vite asset pipeline, and vector icon support so compiled Tailwind CSS v4 applications translate cleanly without Node.js, npm, or a browser runtime.

### CLI & API Additions

- `--css PATH` (repeatable) / `extra_css=[...]`: explicit compiled stylesheet override (takes precedence over Tailwind auto-discovery)
- `--base-url PREFIX` / `base_url="..."`: override Vite `base` URL prefix (otherwise statically extracted from `vite.config.{ts,js,mts,mjs}` without executing JS)
- `--no-hover` / `assume_hover=False`: treat `@media (hover: hover)` as false (defaults to `True` with a single `info` diagnostic)

### Phase 4 Feature Matrix

| Category | Feature | Status | Notes |
|---|---|---|---|
| **Cascade Level 5** | `!important`, `@layer` ordering statements, dotted/nested `@layer`, reversed `!important` layers, inline style precedence | Supported | Full 6-tier rank tuple: normal layered < normal unlayered < normal inline < `!important` unlayered < `!important` layered (reversed) < `!important` inline |
| **At-Rules & Nesting** | `@property` (`initial-value`, `inherits: true \| false`), static `@supports(...)`, recursive CSS nesting (`&`, nested `@media`/`@supports`/`@layer`) | Supported | Non-inheriting `@property` vars reset to `initial-value` on children; `initial` on custom properties triggers `var(--x, fallback)` |
| **Selectors & MQ4** | CSS escape sequences (`\:`, `\/`, `\[`, `\]`, `\.`, hex escapes), `:is()`, `:where()`, `:not()`, `:host`, MQ4 range syntax (`width >= 40rem`, `40rem <= width < 64rem`), `@media (hover: hover \| none)` | Supported | `:where()` contributes `(0,0,0)`; `:is()` contributes max specificity of its entire selector argument list (CSS Selectors Level 4 §4.2); hover gating emits a single `info` diagnostic |
| **Shorthand-Aware Cascade & Window Sizing** | Ranked shorthand/longhand resolution (`padding`, `margin`, `inset`, `border`, `border-{width,color,style,side}`, `border-radius`, `gap`, `flex`, `background`, `box-shadow`), base-rank vs `@media` gating, overlapping `@media` ordering, state-local `--*` custom properties, `@media`-scoped state rules, IACVT invalid `var()` reset, effective-surface wrapper elimination, `WebButton` hover border/text colors, inline `flex`/`grid` containers, `Image` aspect-ratio preservation, configurable `--preferred-width` / `--preferred-height` (`1280×800` fallback for decoupled responsive roots) | Supported / Approximated | Preserves declaration precedence until effective longhands are resolved; `color-mix()`/`oklch()` inside `box-shadow` and gradients resolve cleanly; positioned overlay z-order models CSS2 §E.2 positioned-vs-flow ordering within a single container (not full CSS stacking contexts) |
| **Modern Colors** | `oklch()`, `oklab()`, `color-mix(in oklab \| lab \| oklch \| lch \| hsl \| srgb \| srgb-linear)`, space-separated `rgb(... / a)` & `hsl(... / a)`, `#rgba`/`#rrggbbaa`, `currentColor` | Supported / Approximated | Pure-stdlib CSS Color Level 4 Section 13.2 gamut mapping (`JND = 0.02`, premultiplied alpha). Verified against Tailwind v4 precomputed hex fallbacks (`0/255` diff on 9/10 colors including `#020618e6`, `#4f39f633`, `#00b7d733`; out-of-gamut `emerald-400` `#00d294` vs `#00d492`, diff `2/255`) |
| **CSS Math & Logical Shorthands** | `calc()`, `min()`, `max()`, `clamp()`, `infinity`, bare resolved-`var()` arithmetic, `padding`/`margin`/`inset`/`border-{inline,block}` | Supported | Static expressions fold to `px`; dynamic expressions swap CSS `clamp(min, val, max)` → Slint `clamp(val, min, max)`; `border-radius >= 9999px` clamps to `min(self.width, self.height) / 2` |
| **Visual Fallbacks** | `in oklab` gradients, `background-clip: text` + `color: transparent`, zero/transparent `box-shadow` filtering, `filter: drop-shadow(...)`, centered `left: 50%; translate: -50%`, `.group:hover` inside links, `Window` `border-width` filtering, leading-dot decimal normalization (`.25` → `0.25`) | Supported / Approximated | `background-clip: text` keeps text visible using the first non-transparent gradient stop + `info` diagnostic; `px`-stop repeating radial gradients skip invalid Slint gradient output; `pointer-events: none`, `backdrop-filter`, `filter: blur()`, `scale`, `transition`, `animation` emit `info` diagnostics |
| **Vite Integration** | Static `vite.config.{ts,js,mts,mjs}` `base` extraction, `base_url` asset stripping, automatic `dist/` compiled Tailwind CSS discovery, stale-`mtime` warning, missing-`dist/` warning, multiple `<link rel="stylesheet">` tags, bounded cycle-safe multi-chunk ES `import` traversal (max 64 chunks) | Supported | Strict `web_root` / `dist/` containment; dynamic `import()` and chunk limit overflows emit explicit `warning` diagnostics; never executes JS or invokes Node.js |
| **SVG & Rotation** | Inline `<svg>` shapes (`<path>`, `<rect>`, `<circle>`, `<line>`, `<polyline>`, `<polygon>`), local `<use href="/icons.svg#symbol-id">` sprites (incl. unrolled static-repeater template expressions), `currentColor`, `group-hover` color bindings, `fill-rule: evenodd`, quadratic Bezier `q`/`Q`, `Image` `transform-rotation` | Supported | Verified natively on Slint 1.19.1 (`rotation-angle` avoided as deprecated); unsupported SVG elements (`<filter>`, `<mask>`, `<text>`, `<linearGradient>`, `<radialGradient>`, `<image>`, `<foreignObject>`) emit `warning` diagnostics; hover `rotate` stays static + `info` diagnostic |

## Advanced Reactive Structures & Collections (Phase 5)

Phase 5 extends the shared IR, JavaScript/React frontends, and Slint 1.19.1 backend to support typed structured state and native mutable collections without introducing a JavaScript runtime, Rust glue, or external dependencies.

### Phase 5 Feature Matrix

| Category | Feature | Status | Notes |
|---|---|---|---|
| **IR & Native Model Foundation** | `IRLetAction`, `IRSetFieldAction`, `IRCollectionMutateAction`, typed `IRIndexExpr` / `IRFieldAccessExpr` assignment targets, explicit empty mutable model initialization (`let x: [T] = [];`), repeater item mutation & two-way bindings | Supported | Native Slint `.push()`, `.insert()`, `.remove()`, and indexed assignment notifications; optimizer preserves loop-item references and indexed expressions |
| **Structs, Spread & Destructuring** | Shared `StructRegistry`, TypeScript `useState<Item[]>([])`, nested object/array types, object/array spread (override order), object/array destructuring in declarations & params, React structured state & functional object updaters | Supported | Preserves required-field validation (never silently defaults missing fields) and distinguishes `null` (does not trigger defaults) from `undefined`/missing keys in static destructuring |
| **Vanilla JS Reactive Arrays** | Typed `let` arrays, indexed & nested field writes (bounds-guarded), `arr[arr.length] = v` → `.push(v)`, `push`, `unshift`, `pop`, `shift`, `arr.length = 0`, `splice(start, constDeleteCount, ...items)` (negative index normalization & clamping), static folding of constant pipelines | Supported / Approximated | Multi-argument and self-referencing calls snapshot pre-mutation values into `let` locals; `types_compatible` enforced before emitting any mutation; capturing `pop()`/`shift()` return value requires an explicit `.length > 0` guard |
| **React Immutable Idiom Lowering** | Append/prepend (`[...p, x]`, `[x, ...p]`, `[a, ...p, b]`), slice-based single-index remove/replace/insert, `.concat()`, single-index `.filter((_, i) => i !== idx)`, single-index `.map((item, i) => i === idx ? upd : item)`, `[]` clear, queued functional updaters, mixed scalar/collection snapshot preservation | Supported | Backed by conservative transitive ownership & alias analysis (`collection_analysis.py`) covering `let` reassignment, `if`/`else` branch aliases, nested lists inside `list`-of-structs & computed indexing, child prop read-only verification (incl. `props` destructuring & member access), and fresh-literal init checks; failed setters taint the target state to prevent partial mutations; common op prefixes are factored across branches |
| **Dynamic & Filtered Repeaters** | Dynamic `.map()` repeaters, derived `.filter()` views rendered with conditional `for ... in` items, mixed-sibling spacing adjustment, empty-state rendering | Supported / Approximated | Mixed-sibling container spacing inside filtered repeaters adjusts spacing to prevent collapsed gaps; standalone filtered repeaters carry the documented trailing-padding approximation |
| **Numeric Inference & Indices** | Pre-scan `int` → `float` promotion for scalar states, list elements, and struct fields updated with float literals or `/` division (in both React TSX/bundles and Vanilla JS); whole float literal normalization; guarded runtime `float` indices (`Math.floor(i) == i`) | Supported | Preserves pure-integer counters unchanged while ensuring source TSX and stripped production bundles produce identical float arithmetic; fractional literal indices (`1.5`) emit explicit `warning` diagnostics |
| **React Component Interfaces** | Structured props and render-local values, callback arguments and arity from declarations, invocations, and connected handlers | Supported | Resolves interfaces before lowering components in either frontend. Fixed-arity Slint callbacks carry native structs and models. Omitted optional arguments receive an undefined tag. Incompatible bindings or unresolved interfaces emit source diagnostics. |
| **Nullable and Optional Data** | Typed state, props, struct fields and callback parameters, `??`, guarded member and model access with `?.`, strict comparisons to `null` and `undefined` | Supported | Slint 1.19.1 uses a native `{ tag: int, value: T }` struct. Tag `0` represents undefined or omission, `1` represents null, and `2` represents a present payload. Coalescing selects on the tag, so `0`, `false`, and `""` remain present. Optional callback-prop calls use a native Boolean connection flag. |
| **Prop-Initialized State** | `useState` from supported prop and derived expressions | Supported | Keeps the initializer binding available during construction and freezes the value in Slint's `init` handler. Subsequent prop changes leave state updates to their setters. |
| **Pure JS/TS Functions** | Local and imported functions, named/default/namespace imports, local re-exports, inferred parameter and return types, nested captures, conditionals, early returns, and default parameters | Supported | Reachable calls specialize to private native Slint pure functions. Captured reactive values pass as arguments, so handlers observe React's render snapshot. Object and array destructuring, optional fields, and nullable results retain their shared reactive types. Production bundles resolve static symbols and single-assignment inlining temporaries. |
| **React Reducers** | `useReducer(reducer, initialArg[, init])`, `switch`/`if` reducers over action objects or primitives, multiple dispatches per handler | Supported | Each dispatch specializes the reducer to a queued functional state update, folding literal action discriminants. It follows functional updater semantics and limits. |

### Phase 5 Remaining Limitations

**Compiler Limitations**
- **Nested `const` mutations:** Rejecting nested mutations on `const` objects/arrays is a compiler limitation, not JavaScript semantics (`const` only prevents rebinding in JS).
- **Arbitrary runtime transforms:** Runtime-length `.sort()`, `.reduce()`, general `.filter()` state updates, and general `.map()` state transforms emit explicit diagnostics (no fixed-capacity or unbounded workaround loops).
- **Object identity & shallow spread:** Structural Slint equality is never treated as JavaScript reference identity; object spread is shallow and nested collection references may remain aliased (rejected by ownership analysis).
- **Model handles & read-only props:** Capturing a Slint model handle does not create an independent snapshot. Externally supplied Slint prop models (including `in-out` props and loop items iterating over prop models) are rejected for `IRCollectionMutateAction` with an explicit `warning` diagnostic.
- **Collection edge cases:** Unguarded `pop()`/`shift()` return values, captured `splice()` return arrays, dynamic `splice()` delete counts (> 16 or non-constant), non-zero single-argument `splice(start)`, negative literal indices, fractional literal indices, and unguarded runtime `float` array reads emit explicit `warning` diagnostics.
- **Static interface limits:** Arbitrary unions of different payload types, dynamic object keys, recursive data shapes, and model conversions that change the row schema remain unsupported. A bundle can erase the only evidence for a type, as with an empty model whose rows are never supplied. Such interfaces require source annotations or reachable concrete values.
- **Optional object shapes and calls:** Object member reads share the undefined tag for missing and explicitly undefined fields. Spreading an optional field over an earlier field value is diagnosed because own-property presence affects the result. Optional function-value calls and callback return values consumed by translated React code remain unsupported. Default callback parameters and variadic callbacks remain unsupported in effect handlers.
- **Pure function limits:** Recursive calls, first-class function values, dynamic dispatch, mutations, and browser- or locale-dependent calls are diagnosed. Slint 1.19.1 has no imperative model iteration in pure functions, string slicing for exact runtime `trim()`, or UTF-16 string length. Static string and model operations can fold, and a runtime check of trimmed emptiness is exact. General date calculation and formatting remain unsupported.
- **Reducer limits:** Passing `dispatch` as a value or prop, unsupported action expressions (spread, computed keys, or non-trivial expressions passed to `dispatch()`), reducers with side effects or `throw` on a reached path, nested-break control flow, and imported reducers that reference bindings from their defining module (such as helper functions or module constants) are diagnosed and rejected without partial state mutations.

**Approximations**
- **Filtered repeaters:** Standalone filtered repeaters may include a trailing-padding approximation when trailing items are hidden; filtered `.length` display is not directly backed by a separate filtered Slint model, and loop indices reflect the source model.
- **Bounds-guarded indexed writes:** Indexed array assignment updates existing indices (`0 <= i < length`) and does not extend sparse arrays in Slint (emits an `info` diagnostic).

**Upstream Slint 1.19.1 Limitations**
- **`[float]` model `push`/`insert` Rust-codegen bug:** In Slint 1.19.1 (`i-slint-compiler-1.19.1/generator/rust.rs:5211-5249`), Rust code generation for `ArrayPush`/`ArrayInsert` emits `model.push_row(value)` / `model.insert_row(index, value)` without `as f32`, failing `rustc` (`E0308`) on raw `[float]` models when passed `int` or `f64` literals. The compiler emits an explicit `warning` diagnostic when lowering `.push()`/`.insert()` on a `[float]` model; `[int]` models, indexed `[float]` writes, and `[Struct]` models containing `float` fields compile cleanly in Rust.
