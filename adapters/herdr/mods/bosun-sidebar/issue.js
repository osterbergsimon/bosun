// The issue popup: `bd show <id>` as text, with a close button. Pure drawing: (theme, state, ui).
//   state: { id, title, text: string | null (loading), error: string | null }
//   ui: { close() }
// renderLane: the same dialog for a lane: its report.md (else brief.md) as text, and its PR link.
//   state: { id, title, name: "report" | "brief" | null, text, url: https url | null, loaded: bool }
//   ui: { close(), openUrl(url) }

import { div } from "gpui-kit";
import { v_flex, h_flex, TextView } from "gpui-base";

// A fence longer than any backtick run in the text, so the output can never end the block early.
export function fenced(text) {
  const longest = Math.max(2, ...(String(text).match(/`+/g) ?? []).map((m) => m.length));
  const fence = "`".repeat(longest + 1);
  return `${fence}text\n${text}\n${fence}`;
}

export function renderIssue(t, st, ui) {
  const body = st.error
    ? div().p(12).text_color(t.blocked).child(st.error)
    : st.text == null
      ? div().p(12).text_color(t.dim).child("Loading…")
      : TextView.markdown("bs-issue-text", fenced(st.text)).raw_html(false).selectable(true);
  return v_flex().size_full().min_h(0).bg(t.popover ?? t.chrome).text_color(t.foreground).text_size(12.5)
    .child(h_flex().h(34).flex_none().px(12).gap(8).items_center()
      .child(div().flex_none().text_size(11.5).text_color(t.dim).child(st.id))
      .child(div().flex_1().min_w(0).truncate().font_semibold().child(st.title ?? ""))
      .child(h_flex().id("bs-issue-close").size(22).flex_none().items_center().justify_center().rounded(5)
        .text_color(t.dim).cursor_pointer().hover((s) => s.bg(t.hover).text_color(t.foreground))
        .tooltip("Close (Esc)").on_click(() => ui.close()).child("✕")))
    .child(v_flex().id("bs-issue-scroll").flex_1().min_h(0).px(12).pb(12).overflow_y_scrollbar().child(body));
}

export function renderLane(t, st, ui) {
  const body = !st.loaded
    ? div().p(12).text_color(t.dim).child("Loading…")
    : st.text == null
      ? div().p(12).text_color(t.dim).child("No report or brief written yet.")
      : TextView.markdown("bs-lane-text", fenced(st.text)).raw_html(false).selectable(true);
  return v_flex().size_full().min_h(0).bg(t.popover ?? t.chrome).text_color(t.foreground).text_size(12.5)
    .child(h_flex().h(34).flex_none().px(12).gap(8).items_center()
      .child(div().flex_none().text_size(11.5).text_color(t.dim).child(st.id))
      .child(div().flex_1().min_w(0).truncate().font_semibold().child(st.title ?? ""))
      .when(Boolean(st.name), (el) => el.child(div().flex_none().text_size(11).text_color(t.dim).child(st.name)))
      .when(Boolean(st.url), (el) => el.child(h_flex().id("bs-lane-pr").flex_none().h(22).px(6).items_center().rounded(5)
        .text_size(11).text_color(t.accent).cursor_pointer().hover((s) => s.bg(t.hover))
        .tooltip(st.url).on_click(() => ui.openUrl(st.url)).child("Open PR ↗")))
      .child(h_flex().id("bs-lane-close").size(22).flex_none().items_center().justify_center().rounded(5)
        .text_color(t.dim).cursor_pointer().hover((s) => s.bg(t.hover).text_color(t.foreground))
        .tooltip("Close (Esc)").on_click(() => ui.close()).child("✕")))
    .child(v_flex().id("bs-lane-scroll").flex_1().min_h(0).px(12).pb(12).overflow_y_scrollbar().child(body));
}
