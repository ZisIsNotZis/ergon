# Project reference

Your project owns the work area. Start at `site/index.html`. Ergon loads project assets from `site/` in an isolated frame. Use English labels and durable notes, keeping names and values from my data. Choose the layout and components that fit my work.

For changes where saved state, record identity, or successive decisions affect the outcome, see [Workflow verification](/ergon/workflow.md) with `read`. For handoffs that must be reopened, downloaded, or used in another program, see [Handoff verification](/ergon/handoff.md).

## Business operations

Define business operations in `app.py`. Export a `TOOLS` dictionary. Each key is an operation name, with an entry containing `description`, `input_schema` (JSON Schema), `effect` (`"read"` or `"write"`), and `handler` (a Python callable).

A handler takes `(state, args)` and returns `{"result": ...}`. For a committed change it also returns `"state"` with the full updated structured data. Place all other fields inside `"result"`. For a rejected or already-applied request, return the outcome in `"result"` alone so the saved revision stays put. Use optional `seed()` for empty collections and reusable defaults, and optional `validate_state(state)` to check whether the program can use the saved data.

A separately imported operation can have its files under `tools/<name>/`. When sharing an operation, a `portable.json` entry keyed by `operation:<name>` can list extra files, external dependencies, and sample arguments.

## Page bridge

- `await ergon.call(name, args)` uses the same registered operation as the conversation. It resolves to the handler's `result`. Pass `{artifacts: true}` as a third argument for `{result, artifacts}`. Listen for `ergon:refresh` to reload affected state after an outside change.
- `await ergon.inputs({query, offset, limit})` lists attachments as `{inputs: [{name, path}], next_offset}`. Use `await ergon.input(id)` to read an attachment image as a data URL. Read table rows with `await ergon.input(id, {start_line, line_count, sheet})` using the sheet parameter for Excel when needed. Keep the attachment ID and row with the record when its source matters.
- `await ergon.download("inputs/" + id)` downloads an original using its original name. `await ergon.download(path)` downloads a saved artifact. For browser-generated text, a Blob, or bytes, call `ergon.download(name, content, mime)`.
- `await ergon.link(location.hash)` makes a link back to the current project view. Use a stable location fragment with the saved record's identity. Read it on entry and on `hashchange` so the ordinary link, reload, and Back work.
- `ergon.ask(text, reference)` prepares a conversation message. Give controls accessible names. Use `data-ergon-id` and optional `data-ergon-ref` where stable teaching targets matter. Use `data-ergon-teach="open"` on navigation or on an action that only opens a form. Use a page dialog or inline confirmation for forms because the frame blocks browser-wide dialogs.

## Files and runtime

Use `read` and `shell` to inspect code, `edit` for local changes, and `write` for new files. The shell starts in the draft at `/app`, and edits there are tracked in Git. `/input-manifest.json` maps attachment IDs to original names. Read source bytes from `/inputs/<id>`; use an open stream or supply the format explicitly for readers that need a filename extension. For a deliverable, use `from ergon_artifacts import write_artifact` and `path = write_artifact(filename, content_bytes)`. Store the returned path with its record. The call's new artifacts can be empty if its result points to a file already saved. `/artifacts` holds saved files read-only. Use `/scratch` for temporary work across calls, `/tmp` within a command, and `/out` for deliverables. You can read a saved file from `/scratch/<name>` or pass an artifact path to `present`.

On Windows, use PowerShell. In Python, resolve declared directories with `Path(os.environ.get("ERGON_INPUTS", "/inputs"))` and the corresponding variables `ERGON_INPUT_MANIFEST`, `ERGON_OUT`, `ERGON_ARTIFACTS`, and `ERGON_SCRATCH`. Supply the equivalent Linux path as the fallback. Use `$env:ERGON_SCRATCH` and `$env:ERGON_OUT` in Windows shell commands. For Ergon tool arguments such as read and preview files, keep the logical paths shown above.

Put pinned direct and transitive Python dependencies in `requirements.txt`, one `package==version` per line. Check the import and a representative input in the next shell call. Bundle browser dependencies in `site/`. Known compatible sets include `openpyxl==3.1.5` with `et-xmlfile==2.0.0`, and `CairoSVG==2.7.1` with `cairocffi==1.7.1`, `cffi==1.17.1`, `pycparser==2.22`, `cssselect2==0.7.0`, `tinycss2==1.4.0`, `defusedxml==0.7.1`, and `Pillow==11.0.0`.

## Draft and preview

`workspace_preview` runs the draft on disposable data. Use `call_preview` for operation checks and `browser_preview` for my ordinary page path. After an edit, if the same path still makes sense, call `browser_preview` with only the preview ID to repeat its last action sequence on the new draft. Read the actual page text for functional checks. Use a screenshot from the reached view to check layout and full labels at a realistic width. Before retrying a failed control, check the reported view and control state. `workspace_publish` activates the draft; the published operations write to the live workspace.
