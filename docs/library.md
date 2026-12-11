# Library, pins, forks, promotes and assets

## Library, pins, forks and promotes

The Library is every artifact of a world across its runs, read from the files (ADR 0001): the
typed artifacts the judge projected, the files workers and connectors left, every verdict and
every gate decision. `GET /api/worlds/<id>/library` lists them newest first, each with its type,
title, frontmatter fields, run, workflow version and stage; the page is `/worlds/<id>/library`,
filterable by type, workflow, stage, run and date, and it reloads on `artifact.created`.

- **Pin.** `POST /api/worlds/<id>/pins` (`{"path": "<path in the world folder>", "pinned": true}`)
  marks an artifact as required reading; `pinned: false` clears it. The flag is `pinned: true` in
  the markdown's frontmatter (a binary's in its sidecar), so it survives any database, and every
  change appends `artifact.pinned`. The planner and the worker of every later swarm stage of the
  world get the pinned paths in their prompts under "Pinned references, required reading"; the
  judge does not, it judges the stage's own notes.
- **Fork.** `POST /api/runs/<id>/fork` (`{"stage": n}`) starts a new run of the same workflow
  version that copies the source up to stage `n` and runs on from there: the earlier stages'
  rows keep their status and times, their folders (notes, artifacts, decisions) are copied under
  the fork's own stage ids, and the fork never runs them again. Every stage before `n` must have
  finished (409 otherwise), and a child run is refused (409): its Item goes again from its
  parent. The fork carries `forked_from` and `fork_stage_index`; the source
  lists it under `forks`. The run page offers "Fork from here" on a selected finished stage (and a
  failed run's status line on the stage that failed), so a
  pick gate can be answered differently without redoing the research.
- **Promote.** `POST /api/workflows/<id>/promote` (`{"artifact": "<path>", "stage": n, "version":
  optional}`) starts a run at stage `n` with a Library artifact as its input: stages before `n`
  are inserted `skipped`, the file (with its sidecar, frontmatter kept as provenance) lands in the
  last skipped stage's `artifacts/` folder where later stages' `input` finds it (renamed to stage
  `n`'s `input`, or its one `inputs`, when it names one, so `script-the-chase.md` reaches a render
  that takes `script.md`), and the run carries `promoted_from`. A stage with several `inputs` is
  refused (422): one file cannot stand in for them. `n` must skip at least one stage and start at or before the last (422). The
  Library's "Promote..." picks the workflow and the stage.

### Assets

Each world has `worlds/<id>/assets/`: the operator's reusable files, such as music beds, sound
effects and logos. Nothing is seeded; a new world's folder is empty. Add files on the world's
Assets page (Files, "Upload files"), with `PUT /api/worlds/<id>/assets/<name>` (the body is the
file, `name` a plain file name; the same name replaces it) or by dropping them into the folder,
subfolders included. `GET /api/worlds/<id>/assets` lists them by path (`assets/<name>`) with their
size, and `GET /api/worlds/<id>/files/<path>` serves one, as it serves run files. The page previews
each (an image's thumbnail, an audio player, a video's first frame), and renames
(`PATCH /api/worlds/<id>/assets/<path>` with `{"name"}`, in the same folder, never over another
file) or deletes one (`DELETE /api/worlds/<id>/assets/<path>`). Both refuse paths outside
`assets/`. A package's Owned Folders are assets too, shown as their own groups ([Owned Folders on the Assets page](connectors.md#owned-folders-on-the-assets-page)).

Agents never write there. Swarm agents list them (`list_assets`) to name one in a script; a
connector stage gets the folder as `assets_path` (a package gives its Owned Folders a meaning,
see [Owned Folders on the Assets page](connectors.md#owned-folders-on-the-assets-page)); a Build Session reads them (its
sandbox and hooks allow reads in the world's folder and writes only in the build folder) and is
given their paths to copy into `public/`. Nothing about them is video-specific, and they are
kept out of the graph.

Free CC0 (public domain, no credit needed) beds and effects: [Freesound](https://freesound.org)
with the "Creative Commons 0" license filter, [Kenney's audio packs](https://kenney.nl/assets/category:Audio),
[OpenGameArt](https://opengameart.org) filtered to CC0, and the [Free Music
Archive](https://freemusicarchive.org) filtered to CC0. Check each file's license on its page.

Back to the [README](../README.md).
