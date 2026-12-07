// osascript JXA. Only stdin contains the operation being approved.
// Layout: requester -> AutoSwarm -> target agent, the place, the message, then Allow Once / Deny (default).
ObjC.import("AppKit");
ObjC.import("QuartzCore");
ObjC.import("CoreGraphics");

const WIDTH = 460;
const ALLOW = 1001;
const DENY = 1000;
// NSTextAlignment uses iOS values on arm64 (centre = 1) while the bridge reports the Intel ones (centre = 2).
// executableArchitecture reads -1 under osascript, so lay out one glyph and see which value centres it.
const CENTER = (function () {
    const storage = $.NSTextStorage.alloc.init;
    storage.mutableString.setString("x");
    const style = $.NSMutableParagraphStyle.alloc.init;
    style.alignment = 1;
    storage.addAttributeValueRange($.NSParagraphStyleAttributeName, style, $.NSMakeRange(0, 1));
    const layout = $.NSLayoutManager.alloc.init;
    const container = $.NSTextContainer.alloc.initWithSize($.NSMakeSize(200, 100));
    layout.addTextContainer(container);
    storage.addLayoutManager(layout);
    layout.ensureLayoutForTextContainer(container);
    return layout.usedRectForTextContainer(container).origin.x < 150 ? 1 : 2;
})();
const AGENTS = {
    "claude-code": {name: "Claude", file: "claude-code.svg", tint: [217, 119, 87]},
    "codex": {name: "Codex", file: "codex.svg", tint: [139, 124, 246]},
    "dsh": {name: "DSH", file: "dsh.svg", tint: [77, 107, 254]},
};
let onTick = null;

function checkpoint(line) {
    const data = $(line + "\n").dataUsingEncoding($.NSUTF8StringEncoding);
    $.NSFileHandle.fileHandleWithStandardError.writeData(data);
}

function finish(code) {
    $.NSApplication.sharedApplication.stopModalWithCode(code);
}

function defineClasses() {
    if ($.NSClassFromString("AutoSwarmRelayPanel").isNil()) {
        ObjC.registerSubclass({
            name: "AutoSwarmRelayPanel",
            superclass: "NSPanel",
            methods: {
                // Borderless panels refuse key status by default; Return and Escape need it.
                "canBecomeKeyWindow": {types: ["bool", []], implementation: function () { return true; }},
                "cancelOperation:": {types: ["void", ["id"]], implementation: function (sender) { finish(DENY); }},
            },
        });
    }
    if ($.NSClassFromString("AutoSwarmRelayActions").isNil()) {
        ObjC.registerSubclass({
            name: "AutoSwarmRelayActions",
            methods: {
                "allow:": {types: ["void", ["id"]], implementation: function (sender) { finish(ALLOW); }},
                "deny:": {types: ["void", ["id"]], implementation: function (sender) { finish(DENY); }},
                "tick:": {types: ["void", ["id"]], implementation: function (timer) { if (onTick) onTick(); }},
            },
        });
    }
}

function text(value) {
    return typeof value === "string" ? value : "";
}

function model(data) {
    if (data.version !== 2) {
        // A connector started before this layout sends only the heading and the raw details.
        return {verb: "", headline: text(data.heading), facts: [], message: text(data.details), from: null, to: null};
    }
    const agent = function (value) { return value && typeof value === "object" ? value : null; };
    return {
        verb: text(data.verb), headline: text(data.headline),
        facts: Array.isArray(data.facts) ? data.facts.map(text).filter(Boolean) : [],
        message: typeof data.message === "string" ? data.message : null,
        from: agent(data.from), to: agent(data.to),
    };
}

function clockOf(data) {
    const now = $.NSDate.date.timeIntervalSince1970;
    const total = Number(data.timeout) > 0 ? Number(data.timeout) : 120;
    const deadline = Number(data.deadline);
    return {total: total, at: deadline > now - 1 && deadline < now + total + 5 ? deadline : now + total};
}

function gray(white, alpha) {
    return $.NSColor.colorWithWhiteAlpha(white, alpha);
}

// Layers take CGColor. NSColor.CGColor comes back as an opaque Ref that kills osascript when assigned,
// so layer colours are created directly.
function cgGray(white, alpha) {
    return $.CGColorCreateSRGB(white, white, white, alpha);
}

function cgRgb(c, alpha) {
    return $.CGColorCreateSRGB(c[0] / 255, c[1] / 255, c[2] / 255, alpha);
}

function rgb(c, alpha) {
    return $.NSColor.colorWithSRGBRedGreenBlueAlpha(c[0] / 255, c[1] / 255, c[2] / 255, alpha);
}

function tint(agent) {
    return agent && AGENTS[agent.key] ? AGENTS[agent.key].tint : [142, 142, 147];
}

function agentName(agent, fallback) {
    if (agent && AGENTS[agent.key]) return AGENTS[agent.key].name;
    return agent && typeof agent.name === "string" && agent.name ? agent.name : fallback;
}

function place(parent, view, x, top) {
    const size = view.frame.size;
    view.frame = $.NSMakeRect(x, parent.frame.size.height - top - size.height, size.width, size.height);
    parent.addSubview(view);
}

function line(value, size, weight, color, width) {
    const field = $.NSTextField.labelWithString(value);
    field.font = $.NSFont.systemFontOfSizeWeight(size, weight);
    field.textColor = color;
    field.alignment = CENTER;
    field.lineBreakMode = $.NSLineBreakByTruncatingTail;
    field.toolTip = value;
    field.frame = $.NSMakeRect(0, 0, width, Math.ceil(field.fittingSize.height));
    return field;
}

function paragraph(value, font, color, width, lines) {
    const field = $.NSTextField.wrappingLabelWithString(value);
    field.maximumNumberOfLines = lines;
    field.cell.truncatesLastVisibleLine = true;
    field.toolTip = value;
    field.font = font;
    field.textColor = color;
    field.alignment = CENTER;
    field.selectable = true;
    field.preferredMaxLayoutWidth = width;
    field.frame = $.NSMakeRect(0, 0, width, Math.ceil(field.fittingSize.height));
    return field;
}

function tile(assets, agent, symbol, size, dark) {
    const info = agent && AGENTS[agent.key];
    const image = info ? $.NSImage.alloc.initWithContentsOfFile(assets + "/" + info.file) : null;
    if (image && !image.isNil()) {
        const view = $.NSImageView.imageViewWithImage(image);
        view.imageScaling = $.NSImageScaleProportionallyUpOrDown;
        view.frame = $.NSMakeRect(0, 0, size, size);
        const shadow = $.NSShadow.alloc.init;
        shadow.shadowColor = gray(0, 0.35);
        shadow.shadowBlurRadius = 10;
        shadow.shadowOffset = $.NSMakeSize(0, -4);
        view.shadow = shadow;
        return view;
    }
    const box = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, size, size));
    box.wantsLayer = true;
    box.layer.cornerRadius = size / 4;
    box.layer.backgroundColor = cgGray(dark ? 1 : 0, 0.08);
    const glyph = $.NSImageView.imageViewWithImage($.NSImage.imageWithSystemSymbolNameAccessibilityDescription(symbol, $()));
    glyph.symbolConfiguration = $.NSImageSymbolConfiguration.configurationWithPointSizeWeight(size * 0.42, 0);
    glyph.contentTintColor = $.NSColor.secondaryLabelColor;
    glyph.frame = $.NSMakeRect(0, 0, size, size);
    box.addSubview(glyph);
    return box;
}

function relayNode(assets, dark) {
    const view = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, 40, 40));
    view.wantsLayer = true;
    view.layer.cornerRadius = 20;
    view.layer.backgroundColor = dark ? cgRgb([31, 31, 37], 1) : cgRgb([250, 250, 252], 1);
    view.layer.borderWidth = 0.5;
    view.layer.borderColor = cgGray(dark ? 1 : 0, 0.1);
    // Start at twelve o'clock and run clockwise; strokeEnd is the share of time left.
    const arc = $.CGPathCreateMutable();
    $.CGPathAddArc(arc, null, 20, 20, 17, Math.PI / 2, -1.5 * Math.PI, true);
    const rings = [cgGray(dark ? 1 : 0, 0.12), cgGray(dark ? 1 : 0, dark ? 0.8 : 0.6)].map(function (color) {
        const shape = $.CAShapeLayer.layer;
        shape.frame = $.NSMakeRect(0, 0, 40, 40);
        shape.path = arc;
        shape.fillColor = cgGray(0, 0);
        shape.strokeColor = color;
        shape.lineWidth = 2.4;
        shape.lineCap = "round";
        view.layer.addSublayer(shape);
        return shape;
    });
    const logo = $.NSImage.alloc.initWithContentsOfFile(assets + "/autoswarm.png");
    if (!logo.isNil()) {
        const image = $.NSImageView.imageViewWithImage(logo);
        image.imageScaling = $.NSImageScaleProportionallyUpOrDown;
        image.frame = $.NSMakeRect(8, 8, 24, 24);
        view.addSubview(image);
    }
    return {view: view, ring: rings[1]};
}

function relayBand(m, assets, dark, width) {
    const height = 122, col = 76, pad = 14, icon = 60, iconTop = 22;
    const band = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, width, height));
    band.wantsLayer = true;
    band.layer.cornerRadius = 18;
    band.layer.backgroundColor = cgGray(dark ? 1 : 0, dark ? 0.05 : 0.04);
    band.layer.borderWidth = 0.5;
    band.layer.borderColor = cgGray(dark ? 1 : 0, dark ? 0.08 : 0.07);
    const ends = [
        {agent: m.from, symbol: "questionmark", fallback: "未知来源", centre: pad + col / 2},
        {agent: m.to, symbol: "folder", fallback: "项目", centre: width - pad - col / 2},
    ];
    ends.forEach(function (end) {
        place(band, tile(assets, end.agent, end.symbol, icon, dark), end.centre - icon / 2, iconTop);
        place(band, line(agentName(end.agent, end.fallback), 13, 0, $.NSColor.secondaryLabelColor, 96), end.centre - 48, iconTop + icon + 8);
    });
    const middle = iconTop + icon / 2;
    const x1 = pad + col + 6, x2 = width - pad - col - 6;
    const track = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, x2 - x1, 2));
    track.wantsLayer = true;
    // Two segments that stop short of the node, coloured from the requester to the target.
    const gap = 24, half = (x2 - x1) / 2;
    const segments = $.CGPathCreateMutable();
    $.CGPathAddRect(segments, null, $.NSMakeRect(0, 0, half - gap, 2));
    $.CGPathAddRect(segments, null, $.NSMakeRect(half + gap, 0, half - gap, 2));
    const mask = $.CAShapeLayer.layer;
    mask.path = segments;
    try {
        const gradient = $.CAGradientLayer.layer;
        gradient.frame = $.NSMakeRect(0, 0, x2 - x1, 2);
        // The array needs CGColor objects; $() alone boxes the bare refs and the gradient draws nothing.
        gradient.colors = $([cgRgb(tint(m.from), 0.9), cgRgb(tint(m.to), 0.9)].map(function (c) { return ObjC.castRefToObject(c); }));
        gradient.startPoint = $.NSMakePoint(0, 0.5);
        gradient.endPoint = $.NSMakePoint(1, 0.5);
        gradient.mask = mask;
        track.layer.addSublayer(gradient);
    } catch (error) {
        track.layer.backgroundColor = cgRgb(tint(m.from), 0.9);
        track.layer.mask = mask;
    }
    place(band, track, x1, middle - 1);
    const node = relayNode(assets, dark);
    place(band, node.view, width / 2 - 20, middle - 20);
    if (m.verb) {
        const verb = line(m.verb, 14, $.NSFontWeightSemibold, $.NSColor.labelColor, x2 - x1 + 24);
        place(band, verb, width / 2 - verb.frame.size.width / 2, middle - 24 - verb.frame.size.height);
    }
    return {view: band, ring: node.ring, height: height};
}

function messageView(message, width, dark) {
    const scroll = $.NSScrollView.alloc.initWithFrame($.NSMakeRect(0, 0, width, 100));
    scroll.drawsBackground = false;
    scroll.borderType = $.NSNoBorder;
    scroll.hasVerticalScroller = true;
    scroll.autohidesScrollers = true;
    const size = scroll.contentSize;
    const view = $.NSTextView.alloc.initWithFrame($.NSMakeRect(0, 0, size.width, size.height));
    view.editable = false;
    view.selectable = true;
    view.richText = false;
    view.drawsBackground = false;
    view.verticallyResizable = true;
    view.horizontallyResizable = false;
    view.autoresizingMask = $.NSViewWidthSizable;
    view.maxSize = $.NSMakeSize(10000000, 10000000);
    view.textContainer.containerSize = $.NSMakeSize(size.width, 10000000);
    view.textContainer.widthTracksTextView = true;
    view.textContainerInset = $.NSMakeSize(9, 10);
    // Plain text only: the request is shown exactly as it will be sent.
    view.string = message;
    view.font = $.NSFont.systemFontOfSize(14);
    view.textColor = $.NSColor.labelColor;
    const style = $.NSMutableParagraphStyle.alloc.init;
    style.lineSpacing = 5;
    view.textStorage.addAttributeValueRange($.NSParagraphStyleAttributeName, style, $.NSMakeRange(0, view.textStorage.length));
    scroll.documentView = view;
    view.layoutManager.ensureLayoutForTextContainer(view.textContainer);
    const used = view.layoutManager.usedRectForTextContainer(view.textContainer).size.height;
    const height = Math.min(188, Math.ceil(used) + 20);
    scroll.frame = $.NSMakeRect(0, 0, width, height);
    // The scroll view manages its own layer, so the well is a separate backing view.
    const well = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, width, height));
    well.wantsLayer = true;
    well.layer.cornerRadius = 12;
    well.layer.masksToBounds = true;
    well.layer.backgroundColor = cgGray(0, dark ? 0.24 : 0.05);
    well.layer.borderWidth = 0.5;
    well.layer.borderColor = cgGray(dark ? 1 : 0, 0.06);
    well.addSubview(scroll);
    return {view: well, scroll: scroll};
}

function button(title, actions, selector) {
    const control = $.NSButton.buttonWithTitleTargetAction(title, actions, selector);
    control.bezelStyle = 1;
    // Extra large (36 pt) on macOS 26 and later; large elsewhere.
    control.controlSize = $.NSClassFromString("NSGlassEffectView").isNil() ? 3 : 4;
    return control;
}

function buildPanel(data, assets) {
    defineClasses();
    const m = model(data);
    const clock = clockOf(data);
    const app = $.NSApplication.sharedApplication;
    const look = app.effectiveAppearance.bestMatchFromAppearancesWithNames($(["NSAppearanceNameAqua", "NSAppearanceNameDarkAqua"]));
    const dark = ObjC.unwrap(look) === "NSAppearanceNameDarkAqua";
    const actions = $.AutoSwarmRelayActions.alloc.init;
    const items = [];
    let top = 14;
    const band = relayBand(m, assets, dark, WIDTH - 28);
    items.push([band.view, 14, top]);
    top += band.height + 18;
    if (m.headline) {
        const size = m.headline.length > 16 ? 19 : 22;
        const head = paragraph(m.headline, $.NSFont.systemFontOfSizeWeight(size, $.NSFontWeightSemibold), $.NSColor.labelColor, WIDTH - 48, 3);
        items.push([head, 24, top]);
        top += head.frame.size.height + 6;
    }
    if (m.facts.length) {
        const facts = paragraph(m.facts.join("\n"), $.NSFont.monospacedSystemFontOfSizeWeight(12, 0), $.NSColor.secondaryLabelColor, WIDTH - 48, 4);
        items.push([facts, 24, top]);
        top += facts.frame.size.height;
    }
    let message = null;
    if (m.message !== null) {
        top += 14;
        message = messageView(m.message, WIDTH - 40, dark);
        items.push([message.view, 20, top]);
        top += message.view.frame.size.height;
    }
    top += 18;
    const allow = button("允许这一次", actions, "allow:");
    const deny = button("拒绝 0:00", actions, "deny:");
    deny.font = $.NSFont.monospacedDigitSystemFontOfSizeWeight(deny.font.pointSize, 0);
    deny.keyEquivalent = "\r";
    allow.keyEquivalent = "";
    const buttonWidth = (WIDTH - 50) / 2;
    const buttonHeight = Math.ceil(deny.fittingSize.height);
    allow.frame = $.NSMakeRect(0, 0, buttonWidth, buttonHeight);
    deny.frame = $.NSMakeRect(0, 0, buttonWidth, buttonHeight);
    items.push([allow, 20, top], [deny, 30 + buttonWidth, top]);
    top += buttonHeight + 16;

    const root = $.NSView.alloc.initWithFrame($.NSMakeRect(0, 0, WIDTH, top));
    root.wantsLayer = true;
    root.autoresizingMask = $.NSViewWidthSizable | $.NSViewHeightSizable;
    items.forEach(function (item) { place(root, item[0], item[1], item[2]); });
    const margin = 40;
    const glassFrame = $.NSMakeRect(margin, margin, WIDTH, top);
    const panelFrame = $.NSMakeRect(0, 0, WIDTH + 2 * margin, top + 2 * margin);
    const container = $.NSView.alloc.initWithFrame(panelFrame);
    container.wantsLayer = true;
    // The system shadows the rectangular window and outlines its corners in dark mode.
    const shadow = $.CALayer.layer;
    shadow.frame = glassFrame;
    shadow.shadowPath = $.CGPathCreateWithRoundedRect($.NSMakeRect(0, 0, WIDTH, top), 26, 26, null);
    shadow.shadowColor = cgGray(0, 1);
    shadow.shadowOpacity = 0.32;
    shadow.shadowRadius = 24;
    shadow.shadowOffset = $.NSMakeSize(0, -12);
    container.layer.addSublayer(shadow);

    let shell;
    if (!$.NSClassFromString("NSGlassEffectView").isNil()) {
        shell = $.NSGlassEffectView.alloc.initWithFrame(glassFrame);
        shell.cornerRadius = 26;
        shell.contentView = root;
    } else {
        shell = $.NSVisualEffectView.alloc.initWithFrame(glassFrame);
        shell.material = $.NSVisualEffectMaterialHUDWindow;
        shell.blendingMode = $.NSVisualEffectBlendingModeBehindWindow;
        shell.state = $.NSVisualEffectStateActive;
        shell.wantsLayer = true;
        shell.layer.cornerRadius = 26;
        shell.layer.masksToBounds = true;
        shell.addSubview(root);
    }
    container.addSubview(shell);
    const panel = $.AutoSwarmRelayPanel.alloc.initWithContentRectStyleMaskBackingDefer(
        panelFrame, $.NSWindowStyleMaskBorderless, $.NSBackingStoreBuffered, false);
    panel.opaque = false;
    panel.backgroundColor = $.NSColor.clearColor;
    panel.hasShadow = false;
    panel.level = $.NSModalPanelWindowLevel;
    panel.hidesOnDeactivate = false;
    panel.movableByWindowBackground = true;
    panel.contentView = container;
    panel.title = "AutoSwarm";
    panel.defaultButtonCell = deny.cell;
    panel.initialFirstResponder = deny;
    panel.center;

    function update() {
        const left = Math.max(0, Math.ceil(clock.at - $.NSDate.date.timeIntervalSince1970));
        deny.title = "拒绝 " + Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
        band.ring.strokeEnd = left / clock.total;
    }
    update();
    return {
        panel: panel, root: root, allow: allow, deny: deny, message: message,
        start: function () {
            onTick = update;
            const timer = $.NSTimer.timerWithTimeIntervalTargetSelectorUserInfoRepeats(0.5, actions, "tick:", $(), true);
            $.NSRunLoop.currentRunLoop.addTimerForMode(timer, $.NSRunLoopCommonModes);
        },
        shown: function () {
            // Overlay scrollers stay hidden until used; show once that the message continues.
            if (message) message.scroll.flashScrollers;
        },
    };
}

function assetsDir() {
    const args = ObjC.deepUnwrap($.NSProcessInfo.processInfo.arguments);
    const script = args.filter(function (arg) { return /daily_dialog\.js$/.test(arg); })[0] || "";
    return $(script).stringByDeletingLastPathComponent.js + "/dialog-assets";
}

function run() {
    const bytes = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
    const data = JSON.parse(ObjC.unwrap($.NSString.alloc.initWithDataEncoding(bytes, $.NSUTF8StringEncoding)));
    const app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    const ui = buildPanel(data, assetsDir());
    ui.start();
    app.activateIgnoringOtherApps(true);
    ui.panel.orderFrontRegardless;
    ui.shown();
    // A programmatic dismissal can return a code belonging to neither button.
    checkpoint("AUTOSWARM_BEFORE_MODAL");
    const response = String(app.runModalForWindow(ui.panel));
    checkpoint("AUTOSWARM_AFTER_MODAL " + response);
    ui.panel.orderOut($());
    return response;
}
