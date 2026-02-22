# Steam Deck Recording Studio

This project adds a lightweight local web UI on top of the existing Steam Deck stitching scripts so you can:

1. Scan your Valve background recordings (and optional clips)
2. Preview the first 30 seconds of any recording with an in-browser player
3. Build a drag-and-drop timeline of clips, tweak start/end trims, and reorder them freely
4. Render a stitched MP4 with ffmpeg
5. Delete unwanted recordings directly from the interface once you're done with them

## Prerequisites

- **Python 3.9+**
- **ffmpeg** available on your `PATH`

## Setup

```bash
# From the project root
python -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

The frontend is plain HTML/CSS/JS served by Flask, so there is no additional build step.

## Running the web UI

```bash
python server.py
```

Then open <http://127.0.0.1:8000> in your browser.

## Screenshot

![Steam Deck Recording Studio UI](steamdeck_studio.png)

> **Transparency note:** Any automated agent (including this one) pushing commits or editing files in this repository must clearly state in each commit message and PR description that the changes were performed by an agent.

### Step-by-step workflow

1. **Scan recordings**
   - Use the filters at the top (game name, include clips, userdata path) and click "Refresh list".
   - Select any rows you want to process. Adjust the start/end offsets (in seconds) per recording for quick trims.
   - Click "Preview" on any row to generate a cached 30-second clip plus a still thumbnail you can view inline before deciding.
2. **Arrange the timeline**
   - Every selected recording appears in the timeline panel where you can reorder clips, tweak trims, or remove them entirely.
   - Use the delete buttons if you want to permanently remove a recording folder from disk after reviewing it.
3. **Stitch & export**
   - Enter an output file path (defaults to `~/Videos/steamdeck_compilation.mp4`).
   - Optional: keep temporary per-recording MP4s for debugging.
   - Click "Generate video" to kick off the background job, then monitor logs in the UI.

## API endpoints

- `GET /api/recordings` — discover available recordings (supports `gameName`, `includeClips`, and `userdata` query params)
- `POST /api/preview` — generate (and cache) a 30-second MP4 preview for the requested recording folder
- `POST /api/process` — start a stitch/render job
- `POST /api/delete` — permanently remove one or more recording folders
- `GET /api/jobs/:id` — poll job status/logs
- `GET /api/config` — fetch frontend defaults

These are consumed by the bundled frontend but can also be scripted.

## Notes & tips

- The stitching pipeline reuses `convert_valve_video.decode_video` to merge Valve's DASH segments into MP4 per recording, then trims (if requested) with `ffmpeg` stream-copy for speed before concatenating.
- Make sure your Steam Deck has synced recordings to the machine running the server (they live under `~/.local/share/Steam/userdata/**/gamerecordings`).
- Use the delete controls carefully: they remove the original Valve recording folder (and cached preview) from disk, so double-check before confirming.
- The UI runs jobs sequentially per request. Avoid starting multiple process jobs simultaneously to keep disk/CPU usage reasonable.

Happy editing!
