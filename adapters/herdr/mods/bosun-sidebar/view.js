// Drawing the tree. Everything here is a function of (theme, tree, ui): no host data reads, so the
// same code renders the live sidebar and the fixture.
//   ui: { now (the clock ages are counted to; none shows no age), narrow, focusedAddr, loading (no status yet), hint, isFolded(key, dflt), toggle(key), focus(node), peek(addr),
//         openIssue(project, issue), openLane(project, lane),
//         menuKey (the row whose menu is open, or null), menuSnap (its frozen entries), setMenu(key | null, items),
//         menuAct(item, project, lane, cx) }

import { div, svg } from "gpui-kit";
import { v_flex, h_flex, Popover } from "gpui-base";
import { menuItems } from "./lane.js";
import { WORD, dotStatus, markColor, prBadge, sharesPr, railLanes, priorityChip, capacityBadge, CAPACITY_SHARE, needsYou, needsShown, NEEDS_SHOWN, QUIET_SHARE, TITLE_SHARE, quietTitle, parkedSummary, railTip, ratchetBadge, ageText, LIVE, coordinatorLine, lineTwo, rowTip, rowTitle, urgent } from "./tree.js";

const ICON = (name) => `mods/bosun-sidebar/${name}.svg`;
const INDENT = 10; // per level: project > coordinator > lane > reviewer
const LINE_1 = 16, LINE_2 = 14; // px, the two lines of a lane row (a bare line_height number is a multiplier)

// Small words that still read at 4.5:1 on a hover or selected fill (tree.test.js states the colours).
const quietColor = (t) => markColor(t.muted, t.foreground, QUIET_SHARE);

// A lane's or coordinator's title: quiet ones recede.
const titleColor = (t, n) => (quietTitle(n) ? markColor(t.muted, t.foreground, TITLE_SHARE) : t.foreground);

// The status mark, in a 14px box so nothing moves when it changes. Working is an arc that spins natively.
export function dot(t, status, size = 8) {
  const box = h_flex().size(14).flex_none().items_center().justify_center();
  if (status === "working") return box.child(svg(ICON("spinner")).size(size).flex_none().text_color(t.working).spin(900));
  const d = div().size(size).flex_none().rounded(size);
  switch (status) {
    case "blocked": return box.child(d.bg(t.blocked));
    case "done": return box.child(d.bg(t.done));
    case "idle": return box.child(d.border(1.5).border_color(t.idle ?? t.dim));
    default: return box.child(d.border(1.5).border_color(t.dim).opacity(0.6));
  }
}

// The Open PRs group's mark: the PR icon, in the color of its worst PR (red failing, amber pending,
// blue passing, dim when none shows a status). A PR is not a lane, so it never takes a lane's dot
// shape, and a closed lane's pending PR does not spin like a live agent.
export function prMark(t, status, size = 12) {
  const color = status === "blocked" ? t.blocked : status === "done" ? t.done : status === "working" ? t.working : t.dim;
  return h_flex().size(14).flex_none().items_center().justify_center().child(svg(ICON("pr")).size(size).text_color(color));
}

function chevron(t, id, open, ui, folded) {
  return h_flex().id(id).size(16).flex_none().items_center().justify_center().rounded(4)
    .text_color(t.dim).cursor_pointer().hover((s) => s.bg(t.hover).text_color(t.foreground))
    .on_click((_e, cx) => { cx.stop_propagation(); ui.toggle(id, folded); cx.notify(); })
    .child(svg(ICON(open ? "chevron-down" : "chevron-right")).size(12));
}

const spacer = () => div().w(16).flex_none();

function pill(t, text, color, tip) {
  return div().flex_none().px(5).h(16).rounded(4).bg(color + "22").text_color(color)
    .text_size(10.5).font_medium().flex().items_center().child(text).when(Boolean(tip), (el) => el.tooltip(tip));
}

// A clickable row: left click focuses the lane's terminal, right click peeks at it.
function rowBase(t, id, node, ui, flex = h_flex, peek = true) {
  const on = (node.address && node.address === ui.focusedAddr) || ui.menuKey === id;
  const base = flex === h_flex ? flex().id(id).w_full().min_w(0).rounded(7).gap(6).items_center()
    : flex().id(id).w_full().min_w(0).rounded(7);
  return base
    .when(on, (el) => el.bg(t.selected))
    .when(Boolean(node.address), (el) => el.cursor_pointer().hover((s) => s.bg(t.hover))
      .on_click(() => ui.focus(node)))
    .when(Boolean(node.address) && peek, (el) => el.on_mouse_down("right", (_e, cx) => { cx.stop_propagation(); ui.peek(node.address); }));
}

// The 1 px line that ends the "Needs you" group and sets one project, or "Other agents", apart from the one above.
const divider = (t) => div().h(1).flex_none().mx(6).mt(4).bg(t.border ?? t.dim);

// The right-click menu of a row: a popover anchored to the row, opened by the right button (left click
// stays on the row). Escape or a press outside closes it (the popover owns both). The entries are frozen when
// it opens (ui.menuSnap), so a refresh cannot change what is under the pointer. Mouse only: key events do not reach a popover's content (tried track_focus).
// The menu starts at the row's text edge and hangs below the row, covering the rows under it until it closes.
function withMenu(t, id, p, l, ui, row, depth) {
  const open = ui.menuKey === id;
  const items = open && ui.menuSnap ? ui.menuSnap : menuItems(l);
  const run = (it, cx) => { ui.setMenu(null); ui.menuAct(it, p, l, cx); cx.notify(); };
  const entry = (it, i) => {
    const el = h_flex().id(`${id}-i${i}`).h(24).px(8).items_center().rounded(5).cursor_pointer()
      .hover((s) => s.bg(t.selected))
      .on_click((_e, cx) => { cx.stop_propagation(); run(it, cx); })
      .child(it.label);
    // A thin divider before the first Copy entry: "go to" above, "copy" below.
    return it.id === "copy" && items[i - 1]?.id !== "copy" && i > 0
      ? v_flex().child(div().h(1).mx(4).my(2).bg(t.border ?? t.dim).opacity(0.5)).child(el) : el;
  };
  return Popover.new(`${id}-menu`).w_full().min_w(0).mouse_button("right").anchor("top_left")
    .open(open)
    .on_open_change((o, cx) => {
      if (o) ui.setMenu(id, menuItems(l)); else if (ui.menuKey === id) ui.setMenu(null);
      cx.notify();
    })
    .trigger(row)
    .content(v_flex().id(`${id}-items`).ml(6 + depth * INDENT + 16).min_w(150).p(4).gap(1).rounded(7).bg(t.popover ?? t.chrome)
      .border(1).border_color(t.border ?? t.dim).text_size(12).text_color(t.foreground)
      .children(items.map(entry)));
}

function coordinatorRow(t, p, ui, depth) {
  const c = p.coordinator;
  const cid = `bs-c-${p.name}`;
  const end = coordinatorLine(c, ui.now);
  const model = c.model ?? c.tier;
  const tip = [`Coordinator · ${WORD[c.status] ?? c.status}`, LIVE.includes(c.status) && ageText(c.since, ui.now), c.address]
    .filter(Boolean).join(" · ");
  const row = rowBase(t, cid, c, ui, h_flex, false).h(26).pl(6 + depth * INDENT).pr(8)
    .tooltip([tip, c.tier && `tier ${c.tier}`].filter(Boolean).join("\n"))
    .child(spacer())
    .child(dot(t, c.status))
    .child(div().flex_1().min_w(0).truncate().text_color(titleColor(t, c)).child("coordinator"))
    .when(Boolean(end), (el) => el.child(div().min_w(0).truncate().text_size(11)
      .text_color(end === model ? t.dim : end.startsWith("needs you") ? markColor(t.blocked, t.foreground) : quietColor(t)).child(end)));
  return withMenu(t, cid, p, c, ui, row, depth);
}

// The lane's detail action, on the PR badge (and on the report mark of a lane with no PR). It sits inside
// a row that focuses on click, so it stops the click; a right press goes through to the row's menu. No padding: the badge keeps its x.
function detailLink(t, id, p, l, ui, tip, color) {
  return h_flex().id(id).flex_none().gap(3).h(LINE_2).items_center().rounded(4).text_color(color).tooltip(tip)
    .cursor_pointer().hover((s) => s.bg(t.hover))
    .on_click((_e, cx) => { cx.stop_propagation(); ui.openLane(p, l); });
}

function laneRows(t, p, l, ui, depth, parent = null, grp = "row") {
  const key = `bs-l-${p.name}/${l.lane_id}`;
  const kids = l.children ?? [];
  const open = kids.length === 0 || !ui.isFolded(key, false);
  const pr = sharesPr(l, parent) ? null : prBadge(l.pr);
  const title = rowTitle(l, parent);
  const { mark, meta, age } = lineTwo(l, parent, ui.now); // The branch is only in the tooltip.
  const shownStatus = open ? null : urgent(kids);
  const rowId = `bs-${grp}-${p.name}/${l.lane_id}`;
  const row = rowBase(t, rowId, l, ui, v_flex, false).pl(6 + depth * INDENT).pr(8).py(4).gap(1)
    .tooltip(rowTip(l, !open, ui.now))
    // A nested row (a reviewer under its lane) draws the guide line under the lane's chevron (16 px wide).
    // The rows touch, so the lines of siblings join.
    .when(Boolean(parent), (el) => el.relative().child(div().absolute().left(6 + (depth - 1) * INDENT + 8)
      .top(0).bottom(0).w(1).bg(t.border ?? t.dim)))
    // Line 1: fold gutter, dot, title. The gutter is the same width with or without children.
    .child(h_flex().w_full().min_w(0).gap(6).items_center().line_height(`${LINE_1}px`)
      .child(kids.length ? chevron(t, key, open, ui, false) : spacer())
      .child(dot(t, dotStatus(l)))
      .child(div().flex_1().min_w(0).truncate().text_color(titleColor(t, l)).child(title))
      .when(Boolean(shownStatus) && shownStatus !== "idle", (el) => el.child(dot(t, shownStatus, 6))))
    // Line 2: meta on the left (truncates), the PR on the right (never cut).
    .when(Boolean(meta) || Boolean(age) || Boolean(pr) || Boolean(mark), (el) => el.child(h_flex().w_full().min_w(0).gap(6).items_center()
      .pl(16 + 14 + 12).text_size(11).line_height(`${LINE_2}px`).text_color(t.dim)
      // Only a report's mark opens the report: "needs you" or an age alone is Herdr's word, not the report's.
      .when(Boolean(mark), (e) => e.child(l.mark && l.doc && !pr
        ? detailLink(t, `bs-rep-${p.name}/${l.lane_id}`, p, l, ui, `${l.mark} · click for details`, markColor(t.blocked, t.foreground)).child(mark)
        : div().flex_none().text_color(markColor(t.blocked, t.foreground)).child(mark)))
      .child(h_flex().flex_1().min_w(0).gap(4).items_center()
        .child(div().min_w(0).truncate().child(meta))
        .when(Boolean(age), (e) => e.child(div().flex_none().text_color(quietColor(t)).child(meta ? `· ${age}` : age))))
      .when(Boolean(pr), (e) => e.child(detailLink(t, `bs-pr-${p.name}/${l.lane_id}`, p, l, ui, pr.tip, t[pr.tone] ?? t.muted)
        .child(svg(ICON("pr")).size(11)).child(div().flex_none().child(pr.text))))));
  return [withMenu(t, rowId, p, l, ui, row, depth), ...(open ? kids.flatMap((k) => laneRows(t, p, k, ui, depth + 1, l, grp)) : [])];
}

// The "Needs you" group above the first project: one row per blocked coordinator or lane, so a folded or
// scrolled-off one is not just a small dot. A row is a second way to the lane: same click, same menu.
// With nothing blocked there is no group at all.
function needsRows(t, tree, ui) {
  const blocked = needsYou(tree, ui.now);
  if (!blocked.length) return [];
  const red = markColor(t.blocked, t.foreground);
  const quiet = quietColor(t);
  const header = h_flex().id("bs-nh").h(22).pl(6).pr(8).gap(6).items_center()
    .child(spacer())
    .child(div().flex_1().min_w(0).truncate().text_size(11.5).font_medium().text_color(red).child("Needs you"))
    .child(div().flex_none().text_size(11).text_color(quiet).child(String(blocked.length)));
  const moreKey = "bs-need-more";
  const folded = ui.isFolded(moreKey, true);
  const { shown, more } = needsShown(blocked, folded, ui.menuKey);
  const rows = shown.map(({ key, project, node, label, mark }) => {
    const row = rowBase(t, key, node, ui, h_flex, false).h(26).pl(6).pr(8)
      .tooltip(`${project.name}\n${rowTip(node, false, ui.now)}`)
      .child(spacer())
      .child(dot(t, "blocked"))
      // The project name gives way long before the label does.
      // No gap: a machine shrunk to nothing must not take any width from the two names.
      .child(h_flex().flex_1().min_w(0).items_center()
        .child(div().mr(6).min_w(0).flex_shrink(1000).truncate().text_color(quiet).child(project.name))
        .child(div().min_w(0).truncate().text_color(t.foreground).child(label))
        // A lane on another machine says which: it gives way first, before the project name and the label.
        .when(Boolean(node.machine), (el) => el.child(div().min_w(0).flex_shrink(1000000).truncate().text_size(11).text_color(quiet).child(`\u00a0\u00a0${node.machine}`))))
      .child(div().flex_none().text_size(11).text_color(red).child(mark));
    return withMenu(t, key, project, node, ui, row, 0);
  });
  if (more > 0 || (!folded && blocked.length > NEEDS_SHOWN)) {
    rows.push(h_flex().id(moreKey).h(22).pl(6).pr(8).gap(6).items_center().rounded(7)
      .cursor_pointer().hover((s) => s.bg(t.hover))
      .on_click((_e, cx) => { ui.toggle(moreKey, true); cx.notify(); })
      .child(spacer()).child(div().w(14).flex_none())
      .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(quiet).child(more > 0 ? `${more} more` : "Show fewer")));
  }
  return [header, ...rows, divider(t)];
}

// The Ready group under a project: a dim subheader, then one row per workable issue.
function readyRows(t, p, ui, depth) {
  const more = (p.ready_count ?? 0) - p.ready.length;
  const rows = [div().pl(6 + depth * INDENT + 16).h(22).flex().items_center().text_size(11).text_color(t.dim)
    .child(more > 0 ? `Ready · ${more} more not shown` : "Ready")];
  for (const r of p.ready) {
    const chip = priorityChip(r.priority);
    const color = t[chip.tone] ?? t.dim;
    rows.push(h_flex().id(`bs-rd-${p.name}/${r.id}`).w_full().min_w(0).h(24).pl(6 + depth * INDENT + 16).pr(8).gap(6)
      .items_center().rounded(7).cursor_pointer().hover((s) => s.bg(t.hover))
      .tooltip([r.id, r.title, r.type].filter(Boolean).join("\n"))
      .on_click(() => ui.openIssue(p, r))
      .child(div().flex_none().w(22).h(16).rounded(4).bg(color + "22").text_color(color).text_size(10.5).font_medium()
        .flex().items_center().justify_center().child(chip.text))
      .child(div().flex_none().text_size(11).text_color(t.dim).child(r.id))
      .child(div().flex_1().min_w(0).truncate().text_color(t.foreground).child(r.title)));
  }
  return rows;
}

// "N ready": folds the Ready group open when there are issues to show.
function readyBadge(t, p, ui, open) {
  const text = `${p.ready_count} ready`;
  if (!p.ready.length) return div().flex_none().text_size(11).text_color(t.dim).tooltip("Issues ready to start").child(text);
  const key = `bs-r-${p.name}`;
  return h_flex().id(key).flex_none().gap(2).items_center().px(3).h(18).rounded(4).text_size(11)
    .text_color(open ? t.foreground : t.dim).cursor_pointer().hover((s) => s.bg(t.hover))
    .tooltip(open ? "Hide the ready issues" : "Show the ready issues")
    .on_click((_e, cx) => { cx.stop_propagation(); ui.toggle(key, true); cx.notify(); })
    .child(svg(ICON(open ? "chevron-down" : "chevron-right")).size(10)).child(text);
}

// The Open PRs group: lanes closed while their PR is open, folded until opened. A dim subheader
// like Ready, with a chevron since it can be long; folded, a dot says if the worst PR needs someone.
function waitingRows(t, p, ui, depth) {
  const key = `bs-w-${p.name}`;
  const open = !ui.isFolded(key, true);
  const sum = parkedSummary(p.parked);
  const header = h_flex().id(key).w_full().h(22).pl(6 + depth * INDENT).pr(8).gap(6).items_center().rounded(7)
    .cursor_pointer().hover((s) => s.bg(t.hover))
    .tooltip(`Lanes closed with their pull request still open\n${sum.tip}`)
    .on_click((_e, cx) => { ui.toggle(key, true); cx.notify(); })
    .child(svg(ICON(open ? "chevron-down" : "chevron-right")).size(12).text_color(t.dim))
    .child(div().flex_1().min_w(0).truncate().text_size(11).text_color(t.dim).child(sum.text))
    .when(!open && Boolean(sum.status), (el) => el.child(prMark(t, sum.status, 11)));
  return [header, ...(open ? p.parked.flatMap((l) => laneRows(t, p, l, ui, depth + 1, null, "pk")) : [])];
}

const NAME_ROW = 21; // the project name row: one text line and the header padding

function projectRows(t, p, ui) {
  const key = `bs-p-${p.name}`;
  const open = !ui.isFolded(key, false);
  const rb = ratchetBadge(p.ratchet);
  const cb = capacityBadge(p.capacity);
  const readyKey = `bs-r-${p.name}`;
  const readyOpen = p.ready.length > 0 && !ui.isFolded(readyKey, true);
  const all = [...(p.coordinator ? [p.coordinator] : []), ...p.lanes];
  const top = open ? null : urgent(all);
  // The chevron, name, badges and count sit on the name row; the word line (kept empty when no cap is hit)
  // hangs below the name, so the header does not jump and nothing floats off the name.
  const onName = (el) => div().flex_none().h(NAME_ROW).flex().items_center().child(el);
  // No cap: nothing hangs below the name, so the content is centred in the 30 px minimum (a project with caps
  // is 39 px: the name row, the 14 px word line and the padding; the word line is reserved only where a cap
  // is set, so a header does not jump when its cap is reached or freed).
  const header = h_flex().id(`bs-ph-${p.name}`).min_h(30).py(2).mt(4).px(6).gap(6).rounded(7)
    .when(Boolean(cb), (el) => el.items_start()).when(!cb, (el) => el.items_center())
    .cursor_pointer().hover((s) => s.bg(t.hover))
    .on_click((_e, cx) => { ui.toggle(key, false); cx.notify(); })
    .when(Boolean(p.repo || cb), (el) => el.tooltip([p.repo, cb?.tip].filter(Boolean).join("\n")))
    .child(onName(chevron(t, key, open, ui, false)))
    .child(v_flex().flex_1().min_w(0)
      .child(div().h(NAME_ROW).flex().items_center().min_w(0).child(div().truncate().font_semibold().text_color(t.foreground).child(p.name)))
      .when(Boolean(cb), (el) => el.child(div().h(14).truncate().text_size(10.5).font_medium()
        .text_color(markColor(t.working, t.foreground, CAPACITY_SHARE)).child(cb.text ?? ""))))
    .when(Boolean(rb), (el) => el.child(onName(h_flex().gap(3).items_center().px(5).h(16).rounded(4)
      .bg(t.accent + "22").text_color(t.accent).text_size(10.5).font_medium().tooltip(rb.tip)
      .child(svg(ICON("ratchet")).size(11)).child(rb.text))))
    .when(Boolean(top) && top !== "idle", (el) => el.child(onName(dot(t, top, 6))))
    .when(p.ready_count != null, (el) => el.child(onName(readyBadge(t, p, ui, readyOpen))));
  if (!open) return [header];
  const depth = p.coordinator ? 2 : 1;
  const rows = [header];
  if (readyOpen) rows.push(...readyRows(t, p, ui, 1));
  if (p.coordinator) rows.push(coordinatorRow(t, p, ui, 1));
  for (const l of p.lanes) rows.push(...laneRows(t, p, l, ui, depth));
  if (p.parked.length) rows.push(...waitingRows(t, p, ui, depth - 1));
  if (!all.length) rows.push(div().pl(28).h(22).text_size(11.5).text_color(t.dim).child("No lanes"));
  return rows;
}

// apart: there are projects above, so a line comes first and takes 2 px of the header's own top margin.
function othersRows(t, others, ui, apart) {
  if (!others.length) return [];
  const key = "bs-others";
  const open = !ui.isFolded(key, true);
  const header = h_flex().id("bs-oh").h(30).mt(apart ? 4 : 6).px(6).gap(6).items_center().rounded(7)
    .cursor_pointer().hover((s) => s.bg(t.hover))
    .on_click((_e, cx) => { ui.toggle(key, true); cx.notify(); })
    .child(chevron(t, key, open, ui, true))
    .child(div().flex_1().text_size(11.5).font_medium().text_color(t.dim).child("Other agents"))
    .when(!open, (el) => el.child(dot(t, urgent(others.map((a) => ({ status: a.status }))), 6)))
    .child(div().text_size(11).text_color(t.dim).child(String(others.length)));
  const top = apart ? [divider(t), header] : [header];
  if (!open) return top;
  return [...top, ...others.map((a) => rowBase(t, `bs-o-${a.address}`, a, ui).h(26).pl(6 + INDENT).pr(8)
    .child(spacer()).child(dot(t, a.status))
    .child(div().flex_1().min_w(0).truncate().text_color(t.muted)
      .child([a.space_name, a.pane_name || a.title || a.program?.name].filter(Boolean).join(" · ") || a.address)))];
}

// The rail: one dot per lane, a letter per project.
function railRows(t, tree, ui) {
  const out = [];
  // A reviewer nested under the lane it reviews gets a smaller dot (6 px, as the urgent-child dot), so the rail shows what belongs together.
  const cell = (id, node, tip, size = 8) => h_flex().id(id).h(22).w_full().items_center().justify_center().rounded(6)
    .when(node.address === ui.focusedAddr, (el) => el.bg(t.selected))
    .tooltip(tip)
    .when(Boolean(node.address), (el) => el.cursor_pointer().hover((s) => s.bg(t.hover))
      .on_click(() => ui.focus(node))
      .on_mouse_down("right", (_e, cx) => { cx.stop_propagation(); ui.peek(node.address); }))
    .child(dot(t, dotStatus(node), size));
  for (const [i, p] of tree.projects.entries()) {
    if (i) out.push(divider(t));
    out.push(h_flex().id(`bs-rp-${p.name}`).h(22).mt(i ? 4 : 6).w_full().items_center().justify_center()
      .text_size(11).font_semibold().text_color(p.ratchet?.on ? t.accent : t.dim)
      .tooltip([p.name, capacityBadge(p.capacity)?.tip].filter(Boolean).join("\n"))
      .child(p.name.slice(0, 2)));
    if (p.coordinator) out.push(cell(`bs-rc-${p.name}`, p.coordinator, `${p.name} coordinator`));
    for (const { lane, up } of railLanes(p.lanes)) {
      const nested = Boolean(up) && ["reviewer", "design-reviewer"].includes(lane.role);
      out.push(cell(`bs-rl-${p.name}/${lane.lane_id}`, lane, railTip(lane, up), nested ? 6 : 8));
    }
    const sum = parkedSummary(p.parked);
    if (sum) {
      out.push(h_flex().id(`bs-rw-${p.name}`).h(22).w_full().items_center().justify_center().rounded(6)
        .tooltip(`${p.name}\n${sum.tip}`)
        .child(prMark(t, sum.status)));
    }
  }
  return out;
}

export function renderSidebar(t, tree, ui) {
  if (ui.narrow) {
    return v_flex().size_full().min_h(0).bg(t.chrome).text_size(12)
      .child(v_flex().id("bs-rail").flex_1().min_h(0).px(4).overflow_y_scrollbar().children(railRows(t, tree, ui)));
  }
  const rows = tree.projects.flatMap((p, i) => [...(i ? [divider(t)] : []), ...projectRows(t, p, ui)]);
  const empty = !tree.projects.length;
  return v_flex().size_full().min_h(0).bg(t.chrome).text_size(12.5)
    .child(h_flex().h(30).flex_none().px(16).gap(6).items_center()
      .child(div().text_size(11.5).font_medium().text_color(t.dim).child("Projects"))
      .when(Boolean(ui.sample), (el) => el.child(pill(t, "sample data", t.dim, ui.sample))))
    .when(Boolean(ui.hint), (el) => el.child(div().px(16).pb(4).truncate().text_size(11).text_color(t.dim).tooltip(ui.hint).child(ui.hint)))
    // Before the first status nothing is known to be missing. The hint wraps, so its command is never cut.
    .when(empty, (el) => {
      const line = div().flex_none().px(16).pb(4).text_size(11).text_color(quietColor(t));
      return el.child(ui.loading ? line.child("Loading…") : line
        .tooltip("A project shows up here once its coordinator or a lane starts.")
        .child("No bosun projects yet · run bosun project init in a repo"));
    })
    .child(v_flex().id("bs-list").flex_1().min_h(0).px(8).pb(8).overflow_y_scrollbar().mode("hover")
      .children([...needsRows(t, tree, ui), ...rows, ...othersRows(t, tree.others, ui, !empty)]));
}
