# Demos

## Screenshots

`demos/screenshots/` contains screenshots of the synthetic demo case in demo mode (DEMO DATA), captured as 1440x900 viewport screenshots in dark theme with the sidebar expanded, after notifications have faded. The advisory banner stays at the bottom edge of each shot. Long pages are shown in two shots at different scroll positions instead of one full page image.

| File | Shows |
| --- | --- |
| `cases-dashboard.png` | Cases list with the synthetic demo case, open flags and recent activity |
| `case-overview-top.png` | Case overview, top: case brief, statement relationship map and counts |
| `case-overview-people.png` | Case overview, scrolled: people mentioned without a statement, statements and flags at a glance |
| `comparison-flag.png` | Comparison view with a possible contradiction flag open |
| `report-page-top.png` | Advisory report, top: report controls, case metadata and advisory statement |
| `report-page-appendix.png` | Advisory report, end of the appendix: actions per statement and the evidence integrity ledger |

The sidebar scrolls with the page, so the navigation links show only in the shots taken at the top of a page.

All names and content in the screenshots are synthetic.

## Run the demo

```bash
npm install
npm run dev
```

Open http://localhost:3000. With no backend settings the app runs in demo mode.

The two demo video clips are not included in this release. Demo mode still works with the text statement, and the demo case transcripts, claims and flags come from `src/demo/fixtures/`. The two video statements show the simulated player instead of a video.

To restore the clips:

1. Put `eli-navarro.mp4` and `priya-shah.mp4` back in `public/demo/`.
2. In `src/lib/demo-fixtures.ts`, add them to `MEDIA_BY_SPEAKER`: `"eli navarro": "/demo/eli-navarro.mp4"` and `"priya shah": "/demo/priya-shah.mp4"`.

Use only clips that are synthetic and cleared for publication.

## Record a walkthrough

`npm run demo` records a demo walkthrough with Playwright into `demo-output/` (git ignored). It needs the Playwright browser, installed once with `npx playwright install chromium`, and ffmpeg on PATH for the MP4 file. Without ffmpeg only the WebM recording is kept.
