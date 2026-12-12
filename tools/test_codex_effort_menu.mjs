import assert from "node:assert/strict";
import test from "node:test";
import {safeCodeModelMenu} from "../src/Shared/codex-effort.mjs";

const base = "safecode-claude-desktop/";
const fixed = "safecode-claude-desktop-ultra/";
const levels = ["low", "medium", "high", "xhigh", "max"];
const thinking = {effort_options: [...levels, "ultracode"].map(id => ({id, name: id}))};
const claude = {id: "sonnet", thinking};
const gpt = {id: base + "example", thinking};
const ultra = {id: fixed + "example"};
const luna = {id: base + "luna", thinking};
const rows = [claude, gpt, ultra, luna];

function picker(current, list = rows, extra = {}) {
    const events = [];
    const models = current === ultra ? list.map(({thinking, ...rest}) => rest) : list;
    const props = {
        contextModel: current.id, surface: "code", shapedCatalog: {models},
        onModelPick: id => events.push(["model", id]),
        onEffortPicked: id => events.push(["effort", id]),
        ...extra
    };
    const menu = safeCodeModelMenu(props, current.id, {models: list},
        (level, opts) => events.push(["commit", level, opts.defaultWritten]));
    const selected = menu.shapedCatalog.models.find(m => m.id === (menu.contextModel ?? current.id));
    return {menu, props, events, options: selected?.thinking?.effort_options.map(o => o.id)};
}

test("a Claude-only catalog and non-Code surfaces are untouched", () => {
    for (const p of [picker(claude, [claude]), picker(claude, rows, {surface: "chat"})])
        assert.equal(p.menu, p.props);
    const {menu, props, options} = picker(claude);
    assert.deepEqual(options, [...levels, "ultracode"]);
    assert.equal(menu.onEffortPicked, props.onEffortPicked);
    assert.equal(menu.shapedCatalog.models[0], claude);
    assert.deepEqual(menu.shapedCatalog.models, [claude, gpt, luna]);
    assert.equal(props.shapedCatalog.models.length, 4);
});

test("ordinary GPT keeps the native five and dispatches only an offered Ultra route", () => {
    const {menu, options, events} = picker(gpt);
    assert.deepEqual(options, [...levels, "ultra"]);
    assert.equal(menu.skipEffortDefaultWrite("ultra"), true);
    assert.equal(menu.skipEffortDefaultWrite("max"), false);
    for (const level of levels) menu.onEffortPicked(level);
    menu.onEffortPicked("ultracode");
    menu.onEffortPicked("ultra");
    assert.deepEqual(events, [...levels.map(l => ["effort", l]), ["model", ultra.id]]);
    assert.equal(thinking.effort_options.at(-1).id, "ultracode");
});

test("Ultra is visibly selected even if Desktop strips the editable options, and can be left", () => {
    for (const level of levels) {
        const {menu, events, options} = picker(ultra);
        assert.deepEqual(options, [...levels, "ultra"]);
        assert.equal(menu.contextModel, gpt.id);
        assert.equal(menu.hostLeadEffort.thinking(null).effort, "ultra");
        menu.onEffortPicked("ultra");
        menu.onEffortPicked(level);
        assert.deepEqual(events, [["model", gpt.id], ["commit", level, false]]);
    }
});

test("no inferred route for Luna, a revoked model or a disabled preset", () => {
    for (const p of [picker(luna), picker(gpt, [gpt]), picker(gpt, [gpt, {...ultra, disabled:true}])]) {
        assert.deepEqual(p.options, levels);
        p.menu.onEffortPicked("ultra");
        assert.deepEqual(p.events, []);
    }
});

test("new catalog pairs are discovered by ID, independent of order and labels", () => {
    const a = {id: base + "future", thinking: {effort_options: thinking.effort_options.slice(0,3)}};
    const u = {id: fixed + "future", name: "example"};
    const {menu, events, options} = picker(a, [u, ...rows, a], {contextModel: null});
    assert.equal(menu.shapedCatalog.models.length, 4);
    assert.deepEqual(options, ["low", "medium", "high", "ultra"]);
    menu.onEffortPicked("ultra");
    assert.deepEqual(events, [["model", u.id]]);
});
