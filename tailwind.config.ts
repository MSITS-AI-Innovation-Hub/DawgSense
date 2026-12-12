/**
 * Design tokens live primarily in `src/app/globals.css` (`@theme inline`).
 * This file remains for tooling that still references `tailwind.config.ts`
 * (e.g. components.json). Tailwind v4 is driven by CSS + PostCSS.
 */
import type { Config } from "tailwindcss";

const config: Config = {
  content: [
    "./src/pages/**/*.{js,ts,jsx,tsx,mdx}",
    "./src/components/**/*.{js,ts,jsx,tsx,mdx}",
    "./src/app/**/*.{js,ts,jsx,tsx,mdx}",
  ],
};

export default config;
