// Clerk appearance for octo: makes Clerk's prebuilt SignIn, SignUp and UserButton
// look like the rest of the site (src/octo/styles/tokens.css and base.css).
// Passed once to `clerk.load()` in clerk.ts, so it applies to every Clerk component.
//
// Docs: https://clerk.com/docs/js-frontend/guides/customizing-clerk/appearance-prop/overview
//       (and its variables, options and bring-your-own-css pages).
//
// How it is built:
// - `theme: 'simple'` is Clerk's documented clean base: flat buttons with real 1px
//   borders, no gradients or inner shadows. Its default theme draws borders and
//   focus rings as box-shadows behind `[data-variant]` selectors, which `elements`
//   overrides can't beat without leaning on Clerk's internal attributes.
// - `variables` are plain hex copies of the tokens. Clerk mixes shades from them
//   with color-mix() and relative colour syntax, and its docs ask for direct colour
//   values there (it rejects `var(...)` on browsers that can't mix them).
// - `elements` are CSS objects on Clerk's stable `cl-*` elements. They are plain
//   CSS, so they use the tokens directly.

// ---------------------------------------------------------------------------
// Types
//
// Clerk's real type for this object is `Appearance` from `@clerk/ui`
// (dist/internal/appearance.d.ts in @clerk/ui 1.x). That package isn't installed
// here: its bundle loads from the instance's Frontend API at runtime. The
// installed packages only offer `ClerkOptions['appearance']` (typed `any`) and
// `ClerkAppearanceTheme` from `@clerk/shared/types`, which is
// `ClerkAppearanceRegistry['theme']` and stays `any` until `@clerk/ui` registers
// its types. So this mirrors the part of `Appearance` octo uses, with the same
// key names, so a misspelt or renamed variable, option or element fails `tsc`.

type CssColor = string;
type FontWeight = 100 | 200 | 300 | 400 | 500 | 600 | 700 | 800 | 900;

/** `Variables` in @clerk/ui 1.x (current names; colorText etc. are deprecated). */
interface Variables {
  colorPrimary?: CssColor;
  colorPrimaryForeground?: CssColor;
  colorDanger?: CssColor;
  colorSuccess?: CssColor;
  colorWarning?: CssColor;
  colorNeutral?: CssColor;
  colorForeground?: CssColor;
  colorMuted?: CssColor;
  colorMutedForeground?: CssColor;
  colorBackground?: CssColor;
  colorInputForeground?: CssColor;
  colorInput?: CssColor;
  colorShimmer?: CssColor;
  colorRing?: CssColor;
  colorShadow?: CssColor;
  colorBorder?: CssColor;
  colorModalBackdrop?: CssColor;
  fontFamily?: string;
  fontFamilyButtons?: string;
  fontFamilyMono?: string;
  fontSize?: string;
  fontWeight?: { normal?: FontWeight; medium?: FontWeight; semibold?: FontWeight; bold?: FontWeight };
  borderRadius?: string;
  spacing?: string;
}

/** `Options` in @clerk/ui 1.x (formerly `layout`). */
interface Options {
  logoPlacement?: 'inside' | 'outside' | 'none';
  logoImageUrl?: string;
  logoLinkUrl?: string;
  socialButtonsVariant?: 'auto' | 'iconButton' | 'blockButton';
  socialButtonsPlacement?: 'top' | 'bottom';
  showOptionalFields?: boolean;
  termsPageUrl?: string;
  helpPageUrl?: string;
  privacyPageUrl?: string;
  shimmer?: boolean;
  animations?: boolean;
  autoFocus?: boolean;
  elevation?: 'raised' | 'flush';
}

/** CSS property names, camelCase, taken from the DOM's own CSSStyleDeclaration. */
type CssProperty = Exclude<
  { [K in keyof CSSStyleDeclaration]: CSSStyleDeclaration[K] extends string ? K : never }[keyof CSSStyleDeclaration],
  number | 'cssText'
>;
/** A Clerk element style object: CSS properties plus nested `&:hover`-style selectors. */
type ElementCss = { [K in CssProperty]?: string } & { [selector: `&${string}`]: ElementCss };

/** The `cl-*` element keys octo styles (all present in @clerk/ui 1.x `ElementsConfig`). */
type ElementKey =
  | 'button'
  | 'input'
  | 'cardBox'
  | 'card'
  | 'logoBox'
  | 'headerTitle'
  | 'headerSubtitle'
  | 'socialButtonsBlockButton'
  | 'socialButtonsBlockButtonText'
  | 'socialButtonsIconButton'
  | 'dividerLine'
  | 'dividerText'
  | 'formFieldLabel'
  | 'formFieldInput'
  | 'formFieldInput__error'
  | 'formFieldAction'
  | 'formButtonPrimary'
  | 'formResendCodeLink'
  | 'otpCodeFieldInput'
  | 'alternativeMethodsBlockButton'
  | 'identityPreview'
  | 'identityPreviewEditButton'
  | 'backLink'
  | 'headerBackLink'
  | 'footer'
  | 'footerActionLink'
  | 'footerPagesLink'
  | 'userButtonTrigger'
  | 'userButtonPopoverCard'
  | 'userButtonPopoverActionButton'
  | 'userButtonPopoverFooter';

interface Theme {
  theme?: 'clerk' | 'simple';
  variables?: Variables;
  options?: Options;
  elements?: Partial<Record<ElementKey, string | ElementCss>>;
}

/** The part of @clerk/ui's `Appearance` octo uses: a global theme plus per-component overrides. */
export interface OctoAppearance extends Theme {
  signIn?: Theme;
  signUp?: Theme;
  userButton?: Theme;
}

// ---------------------------------------------------------------------------
// Shared pieces

/** octo's focus ring (base.css `.btn:focus-visible`): 2px violet, 2px off the edge. */
const focusRing: ElementCss = {
  '&:focus-visible': { outline: '2px solid var(--focus)', outlineOffset: '2px', boxShadow: 'none' },
};

/** Text links inside Clerk cards: violet, darker on hover, octo's focus ring. */
const link: ElementCss = {
  color: 'var(--accent)',
  fontWeight: '500',
  borderRadius: '2px',
  '&:hover': { color: 'var(--accent-hover)' },
  ...focusRing,
};

/** octo's `.btn--secondary`: card background, 1px rule border, darker rule on hover. */
const secondaryButton: ElementCss = {
  minHeight: '44px',
  color: 'var(--ink)',
  backgroundColor: 'var(--card)',
  borderColor: 'var(--rule)',
  boxShadow: 'none',
  '&:hover': { backgroundColor: 'var(--card)', borderColor: 'color-mix(in oklab, var(--ink) 25%, var(--rule))' },
  ...focusRing,
};

/** SignIn and SignUp cards. Clerk's header title is the page's one h1 on the auth
 *  pages, so it gets octo's head style (Geist 500, tight tracking, ink) at about 24px,
 *  on every step ("Sign in to octo", later "Check your email"). */
const authCard: Theme = {
  elements: {
    headerTitle: {
      fontSize: '1.5rem',
      fontWeight: '500',
      lineHeight: '1.15',
      letterSpacing: 'var(--tracking-tight)',
      color: 'var(--ink)',
      textWrap: 'balance',
    },
    headerSubtitle: { fontSize: 'var(--text-md)', lineHeight: '1.55', color: 'var(--muted)', textWrap: 'pretty' },
    // The card's divider to its footer is a straight hairline, so square its bottom.
    // Side padding eases from Clerk's 40px to 24px on phones (sign-in.css does the same).
    card: { borderRadius: 'var(--radius-lg) var(--radius-lg) 0 0', paddingInline: 'clamp(1.5rem, 6vw, 2.5rem)' },
  },
};

// ---------------------------------------------------------------------------
// The appearance

const SANS = 'Geist, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif'; // --font-sans
const MONO = '"Geist Mono", ui-monospace, "SFMono-Regular", Menlo, monospace'; // --font-mono

export const octoAppearance: OctoAppearance = {
  theme: 'simple',
  variables: {
    colorPrimary: '#5b3cf5', // --accent
    colorPrimaryForeground: '#ffffff', // --accent-ink
    colorDanger: '#c0301f', // --err
    colorSuccess: '#13763f', // --live
    colorForeground: '#15131f', // --ink
    colorMutedForeground: '#6a6680', // --muted
    colorMuted: '#f5f4f9', // --paper
    colorBackground: '#fefeff', // --card
    colorInput: '#fefeff', // --card
    colorInputForeground: '#15131f', // --ink
    // Clerk draws hairlines and hovers as these at 3-28% alpha, so they take the
    // full ink colour: ink at 11% on the card is within a shade of --rule. The
    // main visible borders are set to --rule exactly in `elements`.
    colorNeutral: '#15131f', // --ink
    colorBorder: '#15131f', // --ink
    colorShadow: '#15131f', // --ink
    colorModalBackdrop: '#15131f', // --ink
    // Clerk's own focus ring is a 4px box-shadow in this colour. octo's ring is a
    // 2px outline (`focusRing`), so Clerk's is switched off.
    colorRing: 'transparent',
    fontFamily: SANS,
    fontFamilyButtons: SANS,
    fontFamilyMono: MONO,
    fontSize: '0.9375rem', // --text-md (15px); Clerk derives xs-xl from it
    // Geist is loaded at 400, 500 and 600 only, so "bold" maps to 600, not a faux 700.
    fontWeight: { normal: 400, medium: 500, semibold: 600, bold: 600 },
    borderRadius: '0.625rem', // --radius-md (10px) for buttons and inputs; the card is set below
  },
  options: {
    socialButtonsPlacement: 'top',
    // Google and GitHub as two labelled buttons (a row on wide cards, a stack on narrow ones).
    socialButtonsVariant: 'blockButton',
    // The octo mark above the card's title, as on the earlier sign-in card; it links home.
    logoImageUrl: '/favicon.svg',
    logoLinkUrl: '/',
  },
  elements: {
    // Every Clerk button and input gets octo's focus ring.
    button: focusRing,
    input: {
      '&:focus': { boxShadow: 'none' },
      // Drawn over the 1px border, so a focused field shows one 2px violet edge.
      '&:focus-visible': { outline: '2px solid var(--focus)', outlineOffset: '-1px', boxShadow: 'none' },
    },

    // The card: one 1px rule border and the soft card shadow (base.css `.surface`).
    cardBox: { borderColor: 'var(--rule)', borderRadius: 'var(--radius-lg)', boxShadow: 'var(--shadow-card)' },
    card: { borderColor: 'var(--rule)', boxShadow: 'none' },
    logoBox: { height: '48px', justifyContent: 'center' },
    footer: { background: 'var(--paper)' },
    footerActionLink: link,
    footerPagesLink: { ...link, color: 'var(--muted)' },

    // Google and GitHub, like octo's secondary button.
    socialButtonsBlockButton: secondaryButton,
    socialButtonsIconButton: secondaryButton,
    socialButtonsBlockButtonText: { fontWeight: '500', color: 'var(--ink)' },
    dividerLine: { backgroundColor: 'var(--rule)' },
    dividerText: { color: 'var(--muted)' },

    // Fields: card colour with a 1px rule border, red when Clerk marks the field as
    // wrong (the simple base has no error border of its own; the message below the
    // field is Clerk's, in --err).
    formFieldLabel: { fontWeight: '500', color: 'var(--ink)' },
    formFieldInput: { minHeight: '44px', borderColor: 'var(--rule)' },
    formFieldInput__error: { borderColor: 'var(--err)' },
    otpCodeFieldInput: { borderColor: 'var(--rule)' },
    formFieldAction: link,
    formResendCodeLink: link,
    identityPreview: { borderColor: 'var(--rule)' },
    identityPreviewEditButton: { color: 'var(--accent)', ...focusRing },
    backLink: link,
    headerBackLink: link,
    alternativeMethodsBlockButton: secondaryButton,

    // The primary button, like octo's `.btn--primary`: flat violet, 600 weight.
    formButtonPrimary: {
      minHeight: '44px',
      fontWeight: '600',
      backgroundColor: 'var(--accent)',
      color: 'var(--accent-ink)',
      backgroundImage: 'none',
      boxShadow: 'none',
      '&::after': { display: 'none' },
      '&:hover': { backgroundColor: 'var(--accent-hover)' },
      ...focusRing,
    },

    // UserButton and its menu: the same card look.
    userButtonTrigger: { borderRadius: 'var(--radius-pill)', ...focusRing },
    userButtonPopoverCard: {
      border: '1px solid var(--rule)',
      borderRadius: 'var(--radius-lg)',
      boxShadow: 'var(--shadow-card)',
    },
    userButtonPopoverActionButton: {
      color: 'var(--ink)',
      '&:hover': { backgroundColor: 'var(--tint-soft)' },
      '&:focus-visible': { outline: '2px solid var(--focus)', outlineOffset: '-2px', boxShadow: 'none' },
    },
    userButtonPopoverFooter: { background: 'var(--paper)' },
  },
  signIn: authCard,
  signUp: authCard,
};
