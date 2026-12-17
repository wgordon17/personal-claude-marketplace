# Tracker Thread Brief and Refresh Message

Send the first template (`<!-- brief:begin -->` to `<!-- brief:end -->`) as the first message of the `<KEY> tracker` thread (`root` workspace in `t3.feature_project_id`). Send the second template (`<!-- refresh:begin -->` to `<!-- refresh:end -->`) in queue mode whenever `featctl render html` reports `changed: true`.

<!-- brief:begin -->
[brief {{key}} tracker; written by the orchestrator, not typed by the operator]

This thread only shows the status table for `{{key}}`. It performs no outward action, so it carries no Authority section.

Load `html_render` with `ToolSearch` before first use.

- On a message that starts with `refresh` (for example `refresh height=<n>`): read `{{feature_dir}}/tracker.html` with the `Read` tool, pass its content unchanged to `html_render` with title `{{key}} tracker` and the `height` given in the message directly (do not call `html_preview` first, per Probe 3 `render-measures-height`), and reply with one line: `Updated`.
- On any other message: reply with one line pointing the operator to the `{{key}} orchestrator` thread and do nothing else.

Never read `state.json`, run `featctl`, or modify the HTML.
<!-- brief:end -->

<!-- refresh:begin -->
refresh height=<height from featctl render html>
<!-- refresh:end -->
