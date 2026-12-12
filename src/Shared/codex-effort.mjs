// The authenticated Code catalog already contains both routes. Keep them intact
// for the session manager and present each pair as a single row in the picker.
const normalRoute = "safecode-claude-desktop/";
const ultraRoute = "safecode-claude-desktop-ultra/";
const ultraLevel = {id: "ultra", name: "Ultra"};
const levels = new Set(["low", "medium", "high", "xhigh", "max"]);

export function safeCodeModelMenu(props, resolvedId, catalog, commitEffort) {
    const rows = props.shapedCatalog?.models;
    if (props.surface !== "code" || !rows?.some(row => row.id.startsWith(normalRoute))) return props;

    const byId = new Map(rows.map(row => [row.id, row]));
    const current = props.contextModel ?? resolvedId;
    const fixed = current?.startsWith(ultraRoute);
    const base = fixed ? normalRoute + current.slice(ultraRoute.length) : current;
    const models = rows.filter(row => !row.id.startsWith(ultraRoute) ||
        !byId.has(normalRoute + row.id.slice(ultraRoute.length)));
    const menu = {...props, shapedCatalog: {...props.shapedCatalog, models}};
    if (!base?.startsWith(normalRoute) || !byId.has(base)) return menu;

    const regular = byId.get(base);
    const preset = byId.get(ultraRoute + base.slice(normalRoute.length));
    // The fixed route has no effort controls of its own. When it is active,
    // Desktop strips the controls from every row in its display catalog.
    const thinking = regular.thinking ?? (fixed && catalog?.models.find(row => row.id === base)?.thinking);
    const options = thinking?.effort_options?.filter(option => levels.has(option.id));
    if (!options?.length || regular.disabled) return fixed ? props : menu;

    const available = preset && !preset.disabled && !preset.unsupported;
    if (available) options.push(ultraLevel);
    models[models.indexOf(regular)] = {...regular, thinking: {
        type: "effort", description: thinking.description, effort_options: options
    }};
    // Ultracode is a Claude workflow. Never activate it for a GPT effort pick.
    menu.effortToggle = undefined;
    menu.effortSliderOverlay = undefined;
    menu.contextModel = base;
    if (fixed) {
        // Only the selector sees this extra level. The native effort preference
        // remains one of the five supported values, even across an app restart.
        menu.hostLeadEffort = {
            thinking: () => ({type: "effort", effort: ultraLevel.id}),
            shownId: () => ultraLevel.id,
            listed: value => value, config: value => value,
            pick: value => value, realEffort: value => value
        };
    }
    const skip = props.skipEffortDefaultWrite;
    menu.skipEffortDefaultWrite = level => fixed || level === ultraLevel.id ||
        (typeof skip === "function" ? skip(level) : !!skip);
    menu.onEffortPicked = level => {
        if (props.disabled) return;
        if (level === ultraLevel.id) {
            if (available && !fixed) props.onModelPick(preset.id);
        } else if (options.some(option => option.id === level)) {
            if (fixed) {
                props.onModelPick(regular.id);
                commitEffort(level, {defaultWritten: false});
            } else {
                props.onEffortPicked(level);
            }
        }
    };
    return menu;
}
